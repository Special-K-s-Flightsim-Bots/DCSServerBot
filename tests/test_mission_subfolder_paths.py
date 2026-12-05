"""A mission in a SUBFOLDER of the missions directory is launched, reordered and read.

The console names a mission by its missions-dir-RELATIVE path, extension kept — ``get_mission_list``'s
``name``. Every mission action is posted back with that value, and for a mission in a nested folder it
carries a directory component (``Heli Days\\Civil\\Kavkaz_Civ_04.12.2026_fixed.miz``), where a mission in
the root spells a bare basename.

``_resolve_mission_id`` only knew the full configured path, the basename and the logical name, so the
nested spelling matched nothing and the action refused with ``Mission '<value>' not found on server
'<server>'.`` — the Startup dialog's launch of a nested mission ("the DCS process stays silent"),
the Missions tab's drag-reorder (the WHOLE order refused) and the launch dialog's weather read
(refused by ``_plain_mission_name`` before the resolver even ran).

The paths here are spelled the way the master's ``missionList`` holds them — absolute Windows paths —
while the separators are folded on both sides, so these pins grade the same code on Linux and on the
operator's Windows clone.
"""
from __future__ import annotations

import sys
import types

import pytest

import core.actions as actions_module
from core import Status
from core.actions import ActionContext, action_registry, discover_actions

#: the instance's missions directory, as the master holds it
MISSIONS_DIR = r"C:\Users\Administrator\Saved Games\DCS.EVENT\Missions"
ROOT_MISSION = MISSIONS_DIR + r"\Root_Mission.miz"
NESTED_MISSION = MISSIONS_DIR + r"\Heli Days\Civil\Kavkaz_Civ_04.12.2026_fixed.miz"
SECOND_NESTED = MISSIONS_DIR + r"\МиГов День\МиГов День CSAR.miz"
#: exactly what the Startup dialog posts for the reported mission
POSTED_NESTED = r"Heli Days\Civil\Kavkaz_Civ_04.12.2026_fixed.miz"


# ------------------------------------------------------------------------------------ test doubles

class MissionsServer:
    """A ``Server`` double holding a rotation that contains missions in SUBFOLDERS.

    ``getMissionList`` answers the configured absolute paths (as ``ServerImpl`` does), and
    ``get_missions_dir`` the base the console renders those paths RELATIVE to.
    """

    def __init__(self, name="КВАС СОБЫТИЕ", status=Status.SHUTDOWN,
                 missions=(ROOT_MISSION, NESTED_MISSION, SECOND_NESTED), start=1):
        self.name = name
        self.display_name = name
        self.status = status
        self.locals: dict = {}
        self.maintenance = False
        self._missions = list(missions)
        self._start = start
        self.calls: list[tuple] = []
        self.node = types.SimpleNamespace(name="HYPER-V-1", read_file=self._read_file)

    async def getMissionList(self):
        return list(self._missions)

    async def get_missions_dir(self):
        return MISSIONS_DIR

    async def getStartIndex(self):
        return self._start

    async def setStartIndex(self, index):
        self.calls.append(("setStartIndex", index))
        self._start = index

    async def setMissionList(self, missions):
        self.calls.append(("setMissionList", list(missions)))
        self._missions = list(missions)
        return list(self._missions)

    async def startup(self, **kwargs):
        self.calls.append(("startup", kwargs))
        self.status = Status.RUNNING

    async def _read_file(self, path):
        # the mission is CONFIGURED but its file is gone: the read must get this far for the nested
        # spelling, which is the whole point — the sentence then names the path it looked for.
        raise FileNotFoundError(path)


# ---------------------------------------------------------------------------------- the harness

@pytest.fixture
def actions():
    """The mission plugin's actions, freshly discovered, with the process registry restored after."""
    saved = dict(action_registry())
    actions_module._ACTIONS.clear()
    sys.modules.pop("plugins.mission.actions", None)
    discover_actions(["mission"])
    registry = action_registry()
    assert {"startup_server", "reorder_mission", "read_mission_weather"} <= set(registry)
    try:
        yield registry
    finally:
        actions_module._ACTIONS.clear()
        actions_module._ACTIONS.update(saved)
        sys.modules.pop("plugins.mission.actions", None)


def ctx_for(server) -> ActionContext:
    """The seam's context over a one-server stub cluster — the shape the console builds."""
    return ActionContext(node=None, bus=types.SimpleNamespace(servers={server.name: server}))


async def run(actions, qualname, server, **params):
    return await actions[qualname](ctx_for(server), server_name=server.name, **params)


# ------------------------------------------------------------- 1. the reported launch

@pytest.mark.asyncio
async def test_startup_launches_a_mission_in_a_subfolder(actions):
    """The reported bug: the Startup dialog's posted value is the mission's RELATIVE path.

    It must move the rotation pointer to that mission and launch — never answer
    ``Mission 'Heli Days\\Civil\\…' not found on server 'КВАС СОБЫТИЕ'.``
    """
    server = MissionsServer()
    result = await run(actions, "startup_server", server, mission=POSTED_NESTED)

    assert result.success is True, result.message
    assert ("setStartIndex", 2) in server.calls, "the pointer moved to the nested mission's row"
    assert [call[0] for call in server.calls].count("startup") == 1, "DCS was launched"


@pytest.mark.asyncio
async def test_startup_still_launches_a_root_mission(actions):
    """The ORDINARY path: a root mission's name is a bare basename and must stay untouched.

    The pointer already names it, so the launch writes nothing at all — "doing nothing changes
    nothing" — and DCS still starts.
    """
    server = MissionsServer()
    result = await run(actions, "startup_server", server, mission="Root_Mission.miz")

    assert result.success is True, result.message
    assert ("setStartIndex", 1) not in server.calls, "no write when the choice is the current pointer"
    assert [call[0] for call in server.calls].count("startup") == 1


@pytest.mark.asyncio
async def test_startup_refuses_a_value_that_names_no_configured_mission(actions):
    """Safety: an unrelated absolute path resolves to nothing, so NOTHING starts."""
    server = MissionsServer()
    result = await run(actions, "startup_server", server, mission=r"C:\Windows\system32\evil.miz")

    assert result.success is False
    assert "not found on server" in result.message
    assert server.calls == [], "a refused mission starts nothing"


# ------------------------------------------------------------- 2. the drag-reorder's full order

@pytest.mark.asyncio
async def test_reorder_accepts_an_order_spelled_with_relative_paths(actions):
    """``static/reorder.js`` posts every row's ``data-reorder-id`` — the RELATIVE name.

    One nested row in that list used to refuse the WHOLE order as "not in the list", so no nested
    server could be reordered from the console at all.
    """
    server = MissionsServer(missions=(ROOT_MISSION, NESTED_MISSION))
    order = [r"Heli Days\Civil\Kavkaz_Civ_04.12.2026_fixed.miz", "Root_Mission.miz"]
    result = await run(actions, "reorder_mission", server, order=order)

    assert result.success is True, result.message
    written = [call for call in server.calls if call[0] == "setMissionList"]
    assert written and written[0][1] == [NESTED_MISSION, ROOT_MISSION], "the order really moved"


# ------------------------------------------------------------- 3. the launch dialog's weather read

@pytest.mark.asyncio
async def test_weather_read_accepts_a_mission_in_a_subfolder(actions):
    """The launch dialog reads the weather of the mission it will load, by that same name.

    It used to be refused before any resolution (a value with a separator read as a PATH). It must
    now resolve to the CONFIGURED entry and fail only on the file read itself.
    """
    server = MissionsServer()
    result = await run(actions, "read_mission_weather", server, mission=POSTED_NESTED)

    assert result.status != 400, f"still refused as a path: {result.message}"
    assert result.status == 404
    assert "Kavkaz_Civ_04.12.2026_fixed" in result.message, result.message
    assert "Heli Days" in result.message, "the read resolved to the nested mission's own path"


@pytest.mark.asyncio
async def test_weather_read_still_refuses_an_absolute_path(actions):
    """The guard it kept: a value that NAMES A LOCATION is refused, not resolved."""
    server = MissionsServer()
    result = await run(actions, "read_mission_weather", server, mission=r"C:\Windows\system32\evil.miz")

    assert result.status == 400
    assert "never by a path" in result.message
