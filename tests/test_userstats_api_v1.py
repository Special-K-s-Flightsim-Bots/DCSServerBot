"""The ``/api/v1`` statistics and player reads, driven through the real v1 surface.

Every test builds a FastAPI app and mounts it through ``api_v1.install`` — the one path the bot's own
mount takes, rows and the slice's one hand-written bytes route alike — and calls it through the ASGI
client with an api key. The actions are the shipped ``plugins.userstats.actions`` ones; the database
is a pool double that records every statement it is asked to run, so "no SQL was executed" is a count
and not an intention.

Pinned:

* the ``(method, path) -> action`` rows the discovery yields, their owner, their risk class, their
  empty ``min_auth`` (the class supplies the floor) and ``mcp=False``;
* each row answers 200, the envelope carries no ``code`` and the payload carries the keys the
  corresponding read carries;
* no credential is a 401 on every row — the PERSONAL class floor, not a per-row ``min_auth``;
* an unknown ``server_name`` is the resolver's 404 decided before dispatch, with no statement run;
* a blank ``{ucid}`` is a typed refusal, not an empty record;
* an unknown ``{ucid}`` is 404 with ``"code": "not_found"`` on every player fact;
* a database without the statistics views answers a sentence a client can show, not an exception;
* an over-large ``limit`` is served the ceiling, proven from the recorded statement's own binds;
* the leaderboard answers every metric of its closed list, ranks with the expression its legacy
  route ranks with, and refuses a metric, a sort or a direction outside the list;
* each of the five collapsed ranking routes is answered identically by the one board — for one
  seeded pool, the same first row and the same ranking expression, route by route;
* the four squadron rows: the list and the roster are the SHIPPED reads (parity against the action
  called directly), the detail is the site's own ``squadron_detail`` (its rank and its roster), the
  credit split is one campaign's per-member points, and a widened roster read answers ``[]`` as a
  state while an unknown id on the two reads that assert existence is ``404`` with ``not_found``.
"""
from __future__ import annotations

import contextlib
import datetime
import json
import logging
import sys
import types
from typing import Any, cast

import pytest
from fastapi import FastAPI

import core.actions as actions_module
import plugins.restapi.api_v1 as api_v1
from conftest import asgi_client
from core.action_surface import Risk, endpoint_rows, register_endpoint, reset_endpoints
from core.actions import ActionContext, discover_actions
from plugins.restapi.commands import RestAPI
from psycopg.errors import UndefinedTable
from services.webservice.api_auth import ApiAuthPolicy, ApiVerifier

#: the static key every test that needs one presents
API_KEY = "test-api-key"

#: loopback left open, which is what a plain READ keeps using — the PERSONAL class floor outranks it
OPEN_LOCAL = {"auth": {"api_key": API_KEY},
              "security": {"default": {"local": "none", "trusted": "api_key", "remote": "jwt"}}}

#: the views a database WITH the statistics carries
STATISTICS_TABLES = frozenset({"traps", "missionstats", "mv_site_air_starts", "mv_site_activity"})

UCID = "0" * 31 + "1"


# ------------------------------------------------------------------------------- test doubles

class CursorDouble:
    """A cursor that answers one statement from :meth:`answers` and records it."""

    def __init__(self, recorder: list, answer: Any):
        self._recorder = recorder
        self._answer = answer
        self._rows: list = []
        self._iter: Any = None

    async def execute(self, statement: str, params: Any = None) -> "CursorDouble":
        self._recorder.append((statement, params))
        self._rows = self._answer(statement, params)
        return self

    async def fetchall(self) -> list:
        return list(self._rows)

    async def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def __aiter__(self) -> "CursorDouble":
        self._iter = iter(self._rows)
        return self

    async def __anext__(self) -> Any:
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration


class _CursorContext:
    """``async with conn.cursor(...) as cursor`` — what ``site_reads._fetch_all`` opens."""

    def __init__(self, cursor: CursorDouble):
        self._cursor = cursor

    async def __aenter__(self) -> CursorDouble:
        return self._cursor

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class ConnectionDouble:
    """One connection of :class:`PoolDouble`."""

    def __init__(self, pool: "PoolDouble"):
        self._pool = pool

    async def execute(self, statement: str, params: Any = None) -> CursorDouble:
        return await CursorDouble(self._pool.statements, self._pool.answer).execute(statement, params)

    def cursor(self, row_factory: Any = None) -> _CursorContext:
        return _CursorContext(CursorDouble(self._pool.statements, self._pool.answer))


class _ConnectionContext:
    def __init__(self, pool: "PoolDouble"):
        self._pool = pool

    async def __aenter__(self) -> ConnectionDouble:
        return ConnectionDouble(self._pool)

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class PoolDouble:
    """A pool that answers the statements this slice runs and records every one of them."""

    def __init__(self, answer: Any = None):
        self.statements: list[tuple[str, Any]] = []
        self.answer = answer or statistics_answers()

    def connection(self) -> _ConnectionContext:
        return _ConnectionContext(self)

    def queries(self) -> list[str]:
        """The statements that ran, normalised, for an assertion that reads like one."""
        return [" ".join(statement.split()) for statement, _ in self.statements]


#: The two pilots one seeded ranking holds, best first: the figure each row reports is the board's,
#: the rest is what a legacy row spells around it.
BOARD = [
    {"ucid": "0" * 31 + "2", "nick": "Pilot Two", "date": datetime.datetime(2026, 12, 2, 18, 0),
     "value": 900},
    {"ucid": UCID, "nick": "Pilot One", "date": datetime.datetime(2026, 12, 1, 20, 0),
     "value": 300},
]

#: The same ranking in the legacy ``/leaderboard`` row's own spelling — every column of ``TopKill``,
#: so the collapsed board and the legacy handler answer ONE pool with ONE set of figures.
LEGACY_ITEM = {"row_num": 1, "nick": "Pilot Two", "date": datetime.datetime(2026, 12, 2, 18, 0),
               "kills": 900, "kills_pvp": 400, "deaths": 60, "kdr": 15.0, "deaths_pvp": 25,
               "kdr_pvp": 16.0, "playtime": 32000, "credits": 640}

#: The same ranking in the legacy ``/trueskill`` row's spelling.
LEGACY_TRUESKILL = {"nick": "Pilot Two", "date": datetime.datetime(2026, 12, 2, 18, 0),
                    "kills_pvp": 400, "deaths_pvp": 25, "TrueSkill": 31.75}


#: The figure the seeded ranking holds per board, best row first — so a parity case compares like
#: with like: the legacy row's own column and the board's ``value`` are the same stored figure.
FIGURE = {"kills": (900, 300), "kdr": (15.0, 5.0), "deaths_pvp": (25, 4),
          "trueskill": (31.75, 12.5)}


def board_metric(statement: str) -> str:
    """Which metric of the closed list *statement* selects, read off the figure it carries."""
    from plugins.userstats import actions as userstats_actions

    sql = " ".join(statement.split())
    for name, ranking in userstats_actions._RANKINGS.items():
        if f'{norm(ranking.figure)} AS "value"' in sql:
            return name
    raise AssertionError(f"the statement selects no metric of the closed list: {sql}")


def board_answers() -> Any:
    """``answer(statement, params) -> rows`` for the board AND for the five legacy ranking routes.

    One seeded ranking, spelled the way each statement spells it: the legacy rows carry the legacy
    models' own fields, the board's rows carry the board's. A parity case therefore compares two
    READERS of the same figures, not two hand-typed literals.
    """

    def answer(statement: str, params: Any) -> list:
        sql = " ".join(statement.split())
        if "JOIN players p ON p.ucid = s.player_ucid" in sql:  # the board's own statement
            best, next_best = FIGURE.get(board_metric(statement), (900, 300))
            return [dict(BOARD[0], value=best), dict(BOARD[1], value=next_best)]
        if "WITH result_with_count AS" in sql:          # the legacy /leaderboard statement
            return [dict(LEGACY_ITEM, total_count=len(BOARD))]
        if "JOIN trueskill t" in sql:                   # the legacy /trueskill statement
            return [dict(LEGACY_TRUESKILL)]
        if "FROM players p, statistics s, missions m" in sql:  # the legacy /highscore statements
            if "ROUND(SUM(EXTRACT(EPOCH" in sql:        # its playtime board, a different model
                return [{"nick": BOARD[0]["nick"], "date": BOARD[0]["date"],
                         "playtime": LEGACY_ITEM["playtime"]}]
            return [{"nick": row["nick"], "date": row["date"], "value": row["value"]}
                    for row in BOARD]
        return []

    return answer


def statistics_answers(tables: frozenset = STATISTICS_TABLES) -> Any:
    """``answer(statement, params) -> rows`` for every statement these reads run."""

    def answer(statement: str, params: Any) -> list:
        sql = " ".join(statement.split())
        bound = params if isinstance(params, dict) else {}
        if "JOIN players p ON p.ucid = s.player_ucid" in sql:
            return [dict(row) for row in BOARD]
        if "to_regclass" in sql:
            return [{"present": bound.get("name") in tables}]
        if "DISTINCT server_name FROM missions" in sql:
            return [("SER-1",), ("SER-2",)]
        if "WITH activity AS" in sql:
            return [{"known_pilots": 12, "total_playtime": 72000, "avg_session": 3600,
                     "sessions": 20, "sorties": 34, "missions_flown": 6,
                     "active_this_week": 5, "active_last_week": 4}]
        if "FROM mv_site_air_starts" in sql:
            return [{"week": "2026-W49", "air_starts": 3}]
        if "FROM mv_site_activity" in sql:
            return [{"week": "2026-W49", "playtime": 7200, "pilots": 2, "sorties": 9}]
        if "GROUP BY hour" in sql:
            return [{"hour": 20, "seconds": 18000, "sessions": 4}]
        if "GROUP BY dow" in sql:
            return [{"dow": 6, "seconds": 18000, "sessions": 4}]
        if "FROM mv_site_aircraft" in sql:
            return [{"slot": "F-14B", "playtime": 90000}]
        if "FROM mv_statistics" in sql:
            return [{"slot": "F-14B", "sessions": 7}]
        if "COUNT(*) AS traps" in sql:
            return [{"ucid": UCID, "name": "Pilot", "traps": 12, "average_points": 3.5,
                     "perfect": 2, "night": 1, "last_trap": None}]
        if "ROW_NUMBER() OVER (PARTITION BY t.player_ucid" in sql:
            return [{"ucid": UCID, "time": None, "grade": "OK", "night": False, "points": 5,
                     "wire": 3, "unit_type": "F-14B", "ordinal": 1}]
        if "SELECT DISTINCT t.unit_type" in sql:
            return [{"unit_type": "F-14B"}]
        if "WITH ordered AS" in sql:
            return [{"traps": 12, "name": "Pilot", "average_points": 3.5, "perfect": 2,
                     "night": 1, "last_trap": None, "wires": 4, "streak": 6}]
        if "ORDER BY t.time DESC" in sql:
            return [{"id": 41, "time": None, "unit_type": "F-14B", "grade": "OK", "points": 5,
                     "wire": 3, "night": False, "comment": ""}]
        if "trap_ids" in bound:
            return []
        return []

    return answer


def facts_answers() -> Any:
    """``answer(statement, params) -> rows`` for the player facts, on top of :func:`statistics_answers`.

    The existence probe every player read runs first answers the shipped ``UCID`` and nothing else,
    so "unknown player" is a real 404 path and not a test artefact.
    """
    base = statistics_answers()

    def answer(statement: str, params: Any) -> list:
        sql = " ".join(statement.split())
        bound = params if isinstance(params, dict) else {}
        if "FROM players WHERE ucid" in sql:
            return [{"exists": 1}] if bound.get("ucid") == UCID else []
        if "ms.event = ANY(%(events)s::text[])" in sql:
            t0 = datetime.datetime(2026, 12, 1, 20, 0)
            common = {"mission_id": 1, "init_type": "FA-18C_hornet", "init_side": "2",
                      "mission_name": "Mission A", "mission_theatre": "Caucasus",
                      "server_name": "SER-1"}
            return [dict(common, event="S_EVENT_BIRTH", place="", time=t0),
                    dict(common, event="S_EVENT_LAND", place="Batumi",
                         time=t0 + datetime.timedelta(hours=1))]
        if "target_cat IS NOT NULL" in sql and "S_EVENT_KILL" in sql:
            return [{"mission_id": 1, "time": datetime.datetime(2026, 12, 1, 20, 15),
                     "init_type": "FA-18C_hornet", "target_id": "x", "target_side": "1",
                     "target_type": "MiG-29A", "target_cat": "Airplanes", "weapon": "AIM-120C"}]
        if "FROM refuelingstats r" in sql:
            return [{"mission_id": 1, "init_type": "FA-18C_hornet", "tanker": "KC-135",
                     "fuel_taken": 8500, "transfer_complete": True, "transfer_time": 30.5,
                     "time": datetime.datetime(2026, 12, 1, 20, 20)}]
        if "ms.init_id = %(ucid)s OR ms.target_id" in sql:
            return [{"mission_id": 1, "event": "S_EVENT_LAND", "init_id": UCID,
                     "init_side": "2", "init_type": "FA-18C_hornet", "init_cat": "Airplanes",
                     "target_id": None, "target_side": None, "target_type": None,
                     "target_cat": None, "weapon": "", "place": "Batumi", "comment": "",
                     "time": datetime.datetime(2026, 12, 1, 21, 0)}]
        if "JOIN players p ON p.ucid = s.player_ucid" in sql:
            return [dict(row) for row in BOARD]
        if "FROM statistics s" in sql:
            return [{"module": "F-14B", "kills": 30, "deaths": 10, "playtime": 3600}]
        if "S_EVENT_SHOT" in sql:
            return [{"weapon": "AIM-120C", "shots": 20, "hits": 10}]
        if "FROM squadrons sq" in sql:
            return [{"id": 3, "name": "Red Devils", "credits": 500}]
        if "FROM squadrons s" in sql:
            return [{"name": "Red Devils", "image_url": "https://example.com/rd.png"}]
        if "FROM campaigns WHERE name" in sql or "BETWEEN start AND" in sql:
            return [{"id": 7, "name": "Summer Campaign 2025"}]
        if "FROM credits" in sql:
            return [{"credits": 1500}]
        if "FROM players_badges" in sql:
            return [{"badge_name": "Rookie", "badge_url": "https://example.com/badge.png"}]
        if "SELECT trapsheet FROM traps" in sql:
            return [{"trapsheet": b"\x89PNG\r\n"}]
        if "FROM traps t" in sql:
            return [{"id": 41, "unit_type": "F-14B", "grade": "OK", "comment": "good pass",
                     "place": "CVN-73", "trapcase": 3, "wire": 3, "night": False, "points": 5,
                     "time": None, "trapdata": {"X": [1.0]}, "tgroove": 15.7,
                     "landingdist": -86, "wind": 25}]
        if "trap_ids" in bound:
            return []
        if "FROM missionstats ms" in sql and "init_side" in sql:
            return [{"mission_id": 1, "event": "S_EVENT_KILL", "init_id": UCID, "init_side": "2",
                     "init_type": "FA-18C_hornet", "init_cat": "Airplanes", "target_id": "x",
                     "target_side": "1", "target_type": "MiG-29A", "target_cat": "Airplanes",
                     "weapon": "AIM-120C", "place": "", "comment": "", "time": None}]
        if "FROM refuelingstats" in sql:
            return [{"module": "F-16C_50", "tanker": "KC-135", "refuelings": 5,
                     "fuel_taken": 8500, "avg_fuel": 1700, "avg_time": 30.5, "completed": 4}]
        return base(statement, params)

    return answer


class _Present:
    """A placeholder for the player a server holds — the action only asks whether one is there."""


class _Player:
    """The presence double: a server holds a player iff the requested UCID is one of its own."""

    def __init__(self, ucids: tuple[str, ...]):
        self._ucids = set(ucids)

    def get_player(self, **kwargs: Any) -> Any:
        return _Present() if kwargs.get("ucid") in self._ucids else None


class ServerDouble:
    """The one server a scoped read resolves to, and the players it holds."""

    def __init__(self, name: str = "SER-1", players: tuple[str, ...] = ()):
        self.name = name
        self.display_name = name
        self.locals: dict = {}
        self._players = _Player(players)

    def get_active_players(self, **kwargs: Any) -> list:
        return []

    def get_player(self, **kwargs: Any) -> Any:
        return self._players.get_player(**kwargs)


# ---------------------------------------------------------------------------------- the harness


@pytest.fixture
def rows():
    """The userstats plugin's six rows through the REAL discovery path, with state restored."""
    saved_registry = dict(actions_module.action_registry())
    saved_kinds = dict(actions_module._ACTION_KINDS)
    saved_rows = endpoint_rows()
    for name in ("plugins.userstats.actions", "plugins.userstats.api"):
        sys.modules.pop(name, None)
    actions_module._ACTIONS.clear()
    actions_module._ACTION_KINDS.clear()
    reset_endpoints()
    discover_actions(["userstats"])
    from core.action_surface import discover_endpoints

    discovered = discover_endpoints(["userstats"])
    try:
        yield discovered
    finally:
        reset_endpoints()
        if saved_rows:
            for row in saved_rows:
                register_endpoint(row)
        for name in ("plugins.userstats.actions", "plugins.userstats.api"):
            sys.modules.pop(name, None)
        actions_module._ACTIONS.clear()
        actions_module._ACTIONS.update(saved_registry)
        actions_module._ACTION_KINDS.clear()
        actions_module._ACTION_KINDS.update(saved_kinds)


def plugin_for(app: FastAPI, pool: PoolDouble, *, servers=("SER-1", "SER-2"),
               config: dict | None = None, holders: dict | None = None) -> Any:
    """A plugin double shaped where the v1 guard reads it: a node with a pool, and a bus."""
    holders = holders or {}
    return types.SimpleNamespace(
        node=types.SimpleNamespace(apool=pool, plugins=["userstats"]),
        bus=types.SimpleNamespace(servers={name: ServerDouble(name, holders.get(name, ()))
                                           for name in servers}),
        locals={"DEFAULT": config or OPEN_LOCAL},
        get_config=lambda: config or OPEN_LOCAL,
    )


def mounted(rows, pool: PoolDouble, *, servers=("SER-1", "SER-2"),
            config: dict | None = None, holders: dict | None = None) -> FastAPI:
    """An app carrying the rows, mounted the way the bot mounts them.

    The bytes route is not a row, so it reaches the app through ``install`` too — the plugin's own
    ``v1_routers`` hook — with the same guard, which is what makes its credential floor and its
    PERSONAL class the same as every row's.
    """
    app = FastAPI()
    plugin = plugin_for(app, pool, servers=servers, config=config, holders=holders)
    verifier = ApiVerifier(ApiAuthPolicy.from_plugin_config(plugin.get_config()))
    api_v1.install(app, plugin=plugin, verifier=verifier, rows=rows)
    return app


def context_for(pool: PoolDouble, servers=("SER-1", "SER-2")) -> ActionContext:
    """A machine context (the v1 guard's own scope) for calling an action without the transport."""
    ctx = ActionContext(node=types.SimpleNamespace(apool=pool),
                        bus=types.SimpleNamespace(servers={name: ServerDouble(name)
                                                          for name in servers}))
    ctx._transport = api_v1.TRANSPORT_PLUGIN
    ctx._scope = api_v1.MACHINE_SCOPE
    ctx._audit_user = "[api:key/test]"
    return ctx


#: path -> the keys the matching ``site_reads`` function puts in its dict
EXPECTED = {
    "/api/v1/stats": {"known_pilots", "total_playtime", "avg_session", "sessions", "sorties",
                      "air_starts", "missions_flown", "active_this_week", "active_last_week",
                      "active_change"},
    "/api/v1/stats/activity": {"window", "weeks", "air_starts"},
    "/api/v1/stats/hours": {"hours", "weekdays"},
    "/api/v1/stats/aircraft": {"limit", "rows"},
    "/api/v1/stats/carriers": {"columns", "airframes", "pilots", "totals"},
    f"/api/v1/stats/carriers/{UCID}": {"ucid", "name", "totals", "traps", "achievements",
                                       "page", "truncated"},
    "/api/v1/leaderboard": {"metric", "period", "sort", "direction", "server_name", "limit",
                            "offset", "rows"},
}

#: the rows exactly, in the order the design record lists them
DECLARED = [
    ("GET", "/stats", "get_community_statistics"),
    ("GET", "/stats/activity", "get_activity_statistics"),
    ("GET", "/stats/hours", "get_hours_statistics"),
    ("GET", "/stats/aircraft", "get_aircraft_statistics"),
    ("GET", "/stats/carriers", "get_carrier_board"),
    ("GET", "/stats/carriers/{ucid}", "get_carrier_record"),
    ("GET", "/players", "find_players"),
    ("GET", "/players/{ucid}", "get_player_profile"),
    ("GET", "/players/{ucid}/stats", "get_player_stats"),
    ("GET", "/players/{ucid}/standing", "get_player_standing"),
    ("GET", "/players/{ucid}/progress", "get_player_progress"),
    ("GET", "/players/{ucid}/sorties", "get_player_sorties"),
    ("GET", "/players/{ucid}/modules", "get_player_modules"),
    ("GET", "/players/{ucid}/weapons", "get_player_weapons"),
    ("GET", "/players/{ucid}/squadrons", "get_player_squadrons"),
    ("GET", "/players/{ucid}/credits", "get_player_credits"),
    ("GET", "/players/{ucid}/traps", "get_player_traps"),
    ("GET", "/players/{ucid}/events", "get_player_events"),
    ("GET", "/players/{ucid}/refuelings", "get_player_refuelings"),
    ("GET", "/players/{ucid}/server", "get_player_server"),
    ("GET", "/leaderboard", "get_leaderboard"),
    ("GET", "/squadrons", "list_squadrons"),
    ("GET", "/squadrons/{squadron_id}", "get_squadron"),
    ("GET", "/squadrons/{squadron_id}/members", "list_squadron_members"),
    ("GET", "/squadrons/{squadron_id}/credits", "get_squadron_credits"),
]

#: path -> the keys the matching player fact puts in its answer
FACTS = {
    f"/api/v1/players/{UCID}/modules": {"ucid", "period", "modules", "limit", "offset"},
    f"/api/v1/players/{UCID}/weapons": {"ucid", "period", "weapons", "limit", "offset"},
    f"/api/v1/players/{UCID}/squadrons": {"ucid", "squadrons"},
    f"/api/v1/players/{UCID}/credits": {"ucid", "campaign_id", "campaign", "credits", "rank",
                                        "badge", "squadrons"},
    f"/api/v1/players/{UCID}/traps": {"ucid", "traps", "limit", "offset"},
    f"/api/v1/players/{UCID}/events": {"ucid", "events", "limit", "offset"},
    f"/api/v1/players/{UCID}/refuelings": {"ucid", "refuelings"},
    f"/api/v1/players/{UCID}/sorties": {"ucid", "sorties", "limit", "offset", "server_name",
                                        "start_time", "end_time", "filtered_total"},
    f"/api/v1/players/{UCID}/server": {"ucid", "server"},
}

#: the one hand-written bytes path of this slice
IMAGE_PATH = f"/api/v1/players/{UCID}/traps/41/image"


# ------------------------------------------------------- 1. what the discovery yields, and its shape

def test_the_api_module_declares_exactly_the_rows(rows):
    assert [(row.method, row.path, row.action) for row in rows] == DECLARED
    assert {row.owner for row in rows} == {"userstats"}
    assert [row.risk for row in rows] == [Risk.PERSONAL] * len(DECLARED), \
        "every payload carries pilot names and UCIDs"
    assert [row.min_auth for row in rows] == [""] * len(DECLARED), \
        "the PERSONAL class supplies the api-key floor; the row states none"
    assert [row.mcp for row in rows] == [False] * len(DECLARED), \
        "handing other players' names and UCIDs to an agent is not a decision anybody took"


def test_core_still_declares_no_endpoint_row():
    """``core`` names the surface and holds zero rows: discovery is the only source."""
    saved = endpoint_rows()
    reset_endpoints()
    try:
        import core.action_surface  # noqa: F401 - the module is already imported; the claim is its

        assert endpoint_rows() == ()
    finally:
        for row in saved:
            register_endpoint(row)


# ------------------------------------------------- 2. each row answers 200 with the payload's keys

@pytest.mark.asyncio
async def test_every_row_answers_200_with_the_envelope_and_the_site_reads_keys(rows):
    pool = PoolDouble()
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        answers = {path: await client.get(path, headers={"X-API-Key": API_KEY})
                   for path in EXPECTED}

    for path, response in answers.items():
        assert response.status_code == 200, (path, response.text)
        body = response.json()
        assert body["status"] == "ok", (path, body)
        assert "code" not in body, f"{path} answers an outcome code for an ordinary read"
        assert EXPECTED[path] <= set(body), (path, sorted(EXPECTED[path] - set(body)))
    # the fleet scope comes from the mission history, not from the configured server list
    binds = [params.get("servers") for _, params in pool.statements if isinstance(params, dict)]
    assert ["SER-1", "SER-2"] in binds, f"the fleet scope never bound the history's servers: {binds}"


@pytest.mark.asyncio
async def test_a_named_server_narrows_the_read_to_that_one_server(rows):
    """``server_name`` resolves, and the site_reads statement binds exactly that server."""
    pool = PoolDouble()
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/stats", params={"server_name": "SER-2"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    binds = [params.get("servers") for _, params in pool.statements if isinstance(params, dict)]
    assert ["SER-2"] in binds, f"the read did not bind the named server: {binds}"
    assert not any("DISTINCT server_name FROM missions" in " ".join(sql.split())
                   for sql, _ in pool.statements), "a scoped read still walked the fleet"


@pytest.mark.asyncio
async def test_a_retired_server_counts_in_the_fleet_scope(rows):
    """The scope is the mission history: a server the config no longer lists is still a server."""
    answers = statistics_answers()

    def answer(statement: str, params: Any) -> list:
        if "DISTINCT server_name FROM missions" in " ".join(statement.split()):
            return [("RETIRED-1",)]
        return answers(statement, params)

    pool = PoolDouble(answer=answer)
    app = mounted(rows, pool, servers=())

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/stats", headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    binds = [params.get("servers") for _, params in pool.statements if isinstance(params, dict)]
    assert ["RETIRED-1"] in binds, f"the retired server was dropped from the scope: {binds}"


# ------------------------------------------------------------------ 3. no credential is a 401

@pytest.mark.asyncio
async def test_no_credential_is_401_on_every_row_even_with_loopback_left_open(rows):
    """The PERSONAL class floor outranks the READ class floor's anonymous loopback."""
    app = mounted(rows, PoolDouble())

    async with asgi_client(app) as client:
        answers = {path: await client.get(path) for path in EXPECTED}

    for path, response in answers.items():
        assert response.status_code == 401, (path, response.status_code, response.text)
        assert response.json() == {"detail": api_v1.UNAUTHENTICATED}, path
        assert response.headers["www-authenticate"] == "Bearer"


# ------------------------------------------------- 4. an unknown server: 404, and no SQL at all

@pytest.mark.asyncio
async def test_an_unknown_server_name_is_404_with_no_statement_executed(rows):
    pool = PoolDouble()
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        answers = {path: await client.get(path, params={"server_name": "GHOST-1"},
                                          headers={"X-API-Key": API_KEY})
                   for path in EXPECTED}

    for path, response in answers.items():
        assert response.status_code == 404, (path, response.status_code, response.text)
        assert response.json() == {"status": "error", "message": "Server 'GHOST-1' not found.",
                                   "code": "not_found"}
    assert pool.statements == [], f"a refused name still ran SQL: {pool.queries()}"


@pytest.mark.asyncio
async def test_the_action_refuses_an_unknown_server_itself_with_the_resolvers_sentence():
    """Calling the action off the transport (no pre-dispatch) answers the same sentence."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble()
    result = await userstats_actions.get_community_statistics(context_for(pool),
                                                              server_name="GHOST-1")

    assert result.success is False
    assert result.code == "not_found"
    assert result.message == "Server 'GHOST-1' not found."
    assert pool.statements == [], f"a refused name still ran SQL: {pool.queries()}"


# --------------------------------------------------------------- 5. the {ucid} path segment

@pytest.mark.asyncio
async def test_a_blank_ucid_is_a_typed_refusal_not_an_empty_record(rows):
    pool = PoolDouble()
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/stats/carriers/%20", headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.text
    body = response.json()
    assert body["status"] == "error"
    assert body["message"] == "A UCID is required."
    assert pool.statements == [], f"a blank UCID still ran SQL: {pool.queries()}"


# ------------------------------------------------- 6. a database without the statistics views

@pytest.mark.asyncio
async def test_a_database_without_the_views_answers_a_sentence_not_an_exception(rows):
    """``UndefinedTable`` is caught: the client gets a showable message, never a transport 500.

    The missing object is a STATISTICS view — ``missions`` is a core table and is answered.
    """
    answers = statistics_answers(tables=frozenset())

    def answer(statement: str, params: Any) -> list:
        sql = " ".join(statement.split())
        if any(view in sql for view in ("mv_site_activity", "mv_site_pilots", "mv_site_missions")):
            raise UndefinedTable()
        return answers(statement, params)

    pool = PoolDouble(answer=answer)
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/stats", headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.text
    body = response.json()
    assert body["status"] == "error"
    assert body["message"] == ("This installation has no statistics: the aggregate views the "
                               "statistics are read from are missing.")


# ------------------------------------------------------- 7. the limit bound the row advertises

@pytest.mark.asyncio
async def test_the_aircraft_limit_is_bounded_and_defaults_to_the_panels_five(rows):
    from services.webservice import site_reads

    pool = PoolDouble()
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        default = await client.get("/api/v1/stats/aircraft", headers={"X-API-Key": API_KEY})
        wide = await client.get("/api/v1/stats/aircraft", params={"limit": 500},
                                headers={"X-API-Key": API_KEY})
        zero = await client.get("/api/v1/stats/aircraft", params={"limit": 0},
                                headers={"X-API-Key": API_KEY})

    assert default.status_code == wide.status_code == zero.status_code == 200
    assert default.json()["limit"] == site_reads.AIRCRAFT_ROWS
    assert wide.json()["limit"] == 50, "the row bounds the page at 50 whatever the caller asks"
    assert zero.json()["limit"] == 1, "a page of zero rows is not an answer"


# ------------------------------------------- 8. every player fact answers 200 with its payload

@pytest.mark.asyncio
async def test_every_player_fact_answers_200_with_its_payload(rows):
    pool = PoolDouble(answer=facts_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        answers = {path: await client.get(path, headers={"X-API-Key": API_KEY})
                   for path in FACTS}

    for path, response in answers.items():
        assert response.status_code == 200, (path, response.text)
        body = response.json()
        assert body["status"] == "ok", (path, body)
        assert "code" not in body, f"{path} answers an outcome code for an ordinary read"
        assert FACTS[path] <= set(body), (path, sorted(FACTS[path] - set(body)))
        if path.endswith("/server"):
            assert body["server"] is None, "a player on no server is a success with a null server"


@pytest.mark.asyncio
async def test_the_derived_figures_come_from_the_recorded_counts(rows):
    """PK and K/D are computed from the counts the statement returned — never echoed from the bind."""
    pool = PoolDouble(answer=facts_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        modules = await client.get(f"/api/v1/players/{UCID}/modules",
                                   headers={"X-API-Key": API_KEY})
        weapons = await client.get(f"/api/v1/players/{UCID}/weapons",
                                   headers={"X-API-Key": API_KEY})
        credits = await client.get(f"/api/v1/players/{UCID}/credits",
                                   headers={"X-API-Key": API_KEY})

    module = modules.json()["modules"][0]
    assert module == {"module": "F-14B", "kills": 30, "deaths": 10, "kdr": 3.0, "playtime": 3600}
    weapon = weapons.json()["weapons"][0]
    assert weapon == {"weapon": "AIM-120C", "shots": 20, "hits": 10, "pk": 0.5}
    body = credits.json()
    assert body["campaign"] == "Summer Campaign 2025"
    assert body["campaign_id"] == 7
    assert body["credits"] == 1500
    assert body["rank"] == "Rookie"
    assert body["badge"] == "https://example.com/badge.png"
    assert body["squadrons"] == [{"id": 3, "name": "Red Devils", "credits": 500}]


@pytest.mark.asyncio
async def test_the_server_row_names_the_server_holding_the_player(rows):
    pool = PoolDouble(answer=facts_answers())
    app = mounted(rows, pool, holders={"SER-2": (UCID,)})

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/players/{UCID}/server",
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    assert response.json()["server"] == "SER-2"


# ------------------------------------- 9. a PERSONAL row's credential floor, on a player fact route

@pytest.mark.asyncio
async def test_a_player_fact_is_401_without_a_credential_and_200_with_a_key(rows):
    """The class floor, not a per-row ``min_auth``: no key is a 401 even on open loopback."""
    pool = PoolDouble(answer=facts_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        anonymous = await client.get(f"/api/v1/players/{UCID}/modules")
        keyed = await client.get(f"/api/v1/players/{UCID}/modules",
                                 headers={"X-API-Key": API_KEY})

    assert anonymous.status_code == 401, anonymous.text
    assert anonymous.json() == {"detail": api_v1.UNAUTHENTICATED}
    assert anonymous.headers["www-authenticate"] == "Bearer"
    assert keyed.status_code == 200, keyed.text


# --------------------------------------------------- 10. an unknown UCID is 404 with a code

@pytest.mark.asyncio
async def test_an_unknown_ucid_is_404_with_code_not_found_on_every_fact(rows):
    ghost = "f" * 32
    pool = PoolDouble(answer=facts_answers())
    app = mounted(rows, pool)
    paths = [*FACTS, IMAGE_PATH]

    async with asgi_client(app) as client:
        answers = {path: await client.get(path.replace(UCID, ghost),
                                          headers={"X-API-Key": API_KEY}) for path in paths}

    for path, response in answers.items():
        assert response.status_code == 404, (path, response.status_code, response.text)
        body = response.json()
        assert body["status"] == "error", path
        assert body["code"] == "not_found", path
        assert body["message"] == f"No player with UCID {ghost}.", path


# ---------------------------- 11. an over-large page is clamped in the statement that runs

@pytest.mark.asyncio
async def test_an_oversized_limit_is_clamped_in_the_statement_that_runs(rows):
    """The ceiling is proven from the recorded statement's own binds, not from the echoed value."""
    pool = PoolDouble(answer=facts_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/players/{UCID}/traps",
                                    params={"limit": 5000, "offset": -9},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["limit"] == 200 and body["offset"] == 0
    ran = [(sql, params) for sql, params in pool.statements
           if "FROM traps t" in " ".join(sql.split())]
    assert ran, f"the pass list never ran: {pool.queries()}"
    assert ran[-1][1]["limit"] == 200, "the statement was asked for more than the ceiling"
    assert ran[-1][1]["offset"] == 0, "a negative page start was bound"
    assert body["limit"] == ran[-1][1]["limit"], "the answer echoes a page it did not serve"


# ---------------------------------------------- 12. the hand-written bytes route, and its refusals

@pytest.mark.asyncio
async def test_the_pass_image_is_bytes_on_its_own_route(rows):
    pool = PoolDouble(answer=facts_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        anonymous = await client.get(IMAGE_PATH)
        image = await client.get(IMAGE_PATH, headers={"X-API-Key": API_KEY})

    assert anonymous.status_code == 401, anonymous.text
    assert image.status_code == 200, image.text
    assert image.headers["content-type"] == "image/png"
    assert image.content == b"\x89PNG\r\n"


@pytest.mark.asyncio
async def test_a_pass_without_a_recorded_sheet_is_404_not_found(rows):
    base = facts_answers()

    def answer(statement: str, params: Any) -> list:
        if "SELECT trapsheet FROM traps" in " ".join(statement.split()):
            return [{"trapsheet": None}]
        return base(statement, params)

    pool = PoolDouble(answer=answer)
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(IMAGE_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 404, response.text
    body = response.json()
    assert body["code"] == "not_found"
    assert body["message"] == "No image is recorded for trap 41."


@pytest.mark.asyncio
async def test_a_plugin_module_without_the_hook_mounts_only_its_rows(rows, monkeypatch):
    """The hook is optional: a plugin whose ``api.py`` declares none adds no route to the mount."""
    monkeypatch.setitem(sys.modules, "plugins.nohook.api", types.ModuleType("plugins.nohook.api"))
    pool = PoolDouble(answer=facts_answers())
    app = FastAPI()
    plugin = plugin_for(app, pool)
    plugin.node.plugins = ["nohook"]
    verifier = ApiVerifier(ApiAuthPolicy.from_plugin_config(plugin.get_config()))
    api_v1.install(app, plugin=plugin, verifier=verifier, rows=rows)

    async with asgi_client(app) as client:
        row = await client.get("/api/v1/stats", headers={"X-API-Key": API_KEY})
        image = await client.get(IMAGE_PATH, headers={"X-API-Key": API_KEY})

    assert row.status_code == 200, row.text
    assert image.status_code == 404, "no hook means no hand-written route was mounted"


@pytest.mark.asyncio
async def test_the_image_route_follows_its_own_config_key(rows):
    """``endpoints.v1/<path>`` gates the hook route exactly as it gates a row."""
    config = dict(OPEN_LOCAL,
                  endpoints={"v1/players/{ucid}/traps/{trap_id}/image": {"enabled": False}})
    app = mounted(rows, PoolDouble(answer=facts_answers()), config=config)

    async with asgi_client(app) as client:
        image = await client.get(IMAGE_PATH, headers={"X-API-Key": API_KEY})
        row = await client.get("/api/v1/stats", headers={"X-API-Key": API_KEY})

    assert image.status_code == 404, "the disabled image route answers nothing"
    assert row.status_code == 200, row.text


@pytest.mark.asyncio
async def test_a_reload_removes_the_hand_written_route_with_the_rows(rows):
    """The include list carries the hook's router too, so excluding it unmounts the image route."""
    from services.webservice.registry import exclude_router

    pool = PoolDouble(answer=facts_answers())
    app = FastAPI()
    plugin = plugin_for(app, pool)
    verifier = ApiVerifier(ApiAuthPolicy.from_plugin_config(plugin.get_config()))
    included = api_v1.install(app, plugin=plugin, verifier=verifier, rows=rows)
    assert len(included) == 2, "one include for the rows, one for the plugin's own router"

    removed = exclude_router(app, included)
    assert removed == len(included)
    async with asgi_client(app) as client:
        gone = await client.get(IMAGE_PATH, headers={"X-API-Key": API_KEY})

    assert gone.status_code == 404


# ------------------------------------------------------ 13. the filters a client's query names

@pytest.mark.asyncio
async def test_the_event_filters_travel_as_bounds_and_a_bad_date_is_a_400(rows):
    from datetime import datetime

    pool = PoolDouble(answer=facts_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        filtered = await client.get(f"/api/v1/players/{UCID}/events",
                                    params={"event": "S_EVENT_KILL", "type": "FA-18C_hornet",
                                            "start_time": "2026-12-01"},
                                    headers={"X-API-Key": API_KEY})
        broken = await client.get(f"/api/v1/players/{UCID}/events",
                                  params={"start_time": "not-a-date"},
                                  headers={"X-API-Key": API_KEY})

    assert filtered.status_code == 200, filtered.text
    ran = [(sql, params) for sql, params in pool.statements
           if "FROM missionstats ms" in " ".join(sql.split()) and "init_side" in sql]
    assert ran, f"the event read never ran: {pool.queries()}"
    bound = ran[-1][1]
    assert bound["event"] == "S_EVENT_KILL"
    assert bound["type"] == "FA-18C_hornet"
    assert bound["start_time"] == datetime(2026, 12, 1)

    assert broken.status_code == 400, broken.text
    assert broken.json()["status"] == "error"
    assert broken.json()["message"] == ("'start_time' must be an ISO date or timestamp, such as "
                                        "2026-12-01 or 2026-12-01T20:00:00.")


@pytest.mark.asyncio
async def test_a_campaign_nobody_has_is_404_not_found(rows):
    base = facts_answers()

    def answer(statement: str, params: Any) -> list:
        if "FROM campaigns WHERE name" in " ".join(statement.split()):
            return []
        return base(statement, params)

    pool = PoolDouble(answer=answer)
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/players/{UCID}/credits",
                                    params={"campaign": "Ghost"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 404, response.text
    body = response.json()
    assert body["code"] == "not_found"
    assert body["message"] == "No campaign named 'Ghost'."


# ------------------------------------------- 14. the leaderboard: five ranking routes, one board

#: The rows the discovery yields per ranking metric, and the legacy route each one comes from. The
#: list is the union of what those five routes actually rank, by the legacy models' own field names.
METRICS: tuple[tuple[str, str], ...] = (
    ("kills", "/leaderboard (and its /topkills subset)"),
    ("kills_pvp", "/leaderboard"),
    ("deaths", "/leaderboard"),
    ("kdr", "/leaderboard (and its /topkdr subset)"),
    ("deaths_pvp", "/leaderboard"),
    ("kdr_pvp", "/leaderboard"),
    ("playtime", "/leaderboard (and /highscore's period-bound playtime)"),
    ("credits", "/leaderboard"),
    ("trueskill", "/trueskill"),
    ("air_targets", "/highscore, \"Air Targets\""),
    ("ships", "/highscore, \"Ships\""),
    ("air_defence", "/highscore, \"Air Defence\""),
    ("ground_targets", "/highscore, \"Ground Targets\""),
    ("kd_ratio", "/highscore, \"KD-Ratio\" (unrounded)"),
    ("pvp_kd_ratio", "/highscore, \"PvP-KD-Ratio\" (unrounded)"),
    ("most_efficient_killers", "/highscore, \"Most Efficient Killers\""),
    ("most_wasteful_pilots", "/highscore, \"Most Wasteful Pilots\""),
)

BOARD_PATH = "/api/v1/leaderboard"


def norm(statement: str) -> str:
    """A statement with its whitespace collapsed, for an assertion that reads like one."""
    return " ".join(statement.split())


class _SyncCursor:
    """The synchronous cursor ``StatisticsFilter.detect`` walks for the campaign names."""

    def execute(self, statement: str) -> "_SyncCursor":
        return self

    def fetchall(self) -> list:
        return []

    def __iter__(self) -> Any:
        return iter(())


class _SyncPool:
    """The synchronous pool the legacy ``/highscore`` handler's filter detection reads."""

    def connection(self) -> Any:
        return contextlib.nullcontext(_SyncCursor())


class LegacyRankings(RestAPI):
    """The five legacy ranking handlers with the SERVER RESOLVER replaced by "the fleet".

    Only the resolver is replaced: the statements, their order clauses and the pydantic models are
    the shipped ones, so a comparison against their answer is a comparison against the legacy SQL.
    """

    def __init__(self, pool: PoolDouble) -> None:
        self.apool = pool
        self.log = logging.getLogger("tests.legacy.rankings")
        self.bot = cast(Any, types.SimpleNamespace(
            servers={}, node=types.SimpleNamespace(pool=_SyncPool())))
        self.bus = cast(Any, types.SimpleNamespace(node=types.SimpleNamespace(instances={})))

    def get_resolved_server(self, server_name: Any) -> Any:  # type: ignore[override]
        return (None, None)


def figure_for_alias(statement: str, marker: str) -> str:
    """The select-list expression *statement* gives the output named by *marker*.

    The list is split on commas at parenthesis depth ZERO, so the commas inside ``ROUND(a, 2)`` and
    ``COALESCE(a, b)`` do not split an expression. Quotes are not tracked: no legacy figure carries
    a comma inside a string literal.
    """
    sql = " ".join(statement.split())
    end = sql.index(marker)
    start = sql.rindex("SELECT", 0, end)
    depth = 0
    cut = start
    for index, char in enumerate(sql[start:end]):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            cut = start + index + 1
    return norm(sql[cut:end])


def board_sql(pool: PoolDouble) -> str:
    """The last statement the board ran, normalised."""
    ran = [norm(statement) for statement, _ in pool.statements
           if "JOIN players p ON p.ucid = s.player_ucid" in " ".join(statement.split())]
    assert ran, f"the board never ran: {pool.queries()}"
    return ran[-1]


@pytest.mark.asyncio
async def test_the_board_declares_the_five_legacy_routes_metrics(rows):
    """The closed list is the union of what the five routes rank — never a remembered set."""
    from plugins.userstats import actions as userstats_actions

    assert tuple(userstats_actions._RANKINGS) == tuple(name for name, _ in METRICS)
    assert [row.path for row in rows if row.path == "/leaderboard"] == ["/leaderboard"], \
        "the discovery mounted no /leaderboard row"
    assert all(ranking.figure.strip() for ranking in userstats_actions._RANKINGS.values()), \
        "every metric ranks by an expression, and the expressions are this module's own"


@pytest.mark.asyncio
async def test_every_metric_answers_200_with_its_rows_and_ranks_by_its_own_figure(rows):
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        answers = {metric: await client.get(BOARD_PATH, params={"metric": metric},
                                            headers={"X-API-Key": API_KEY})
                   for metric, _ in METRICS}

    assert len(answers) == len(METRICS), "one request per metric of the closed list"
    for metric, response in answers.items():
        assert response.status_code == 200, (metric, response.text)
        body = response.json()
        assert body["status"] == "ok", (metric, body)
        assert "code" not in body, f"{metric} answers an outcome code for an ordinary read"
        assert body["metric"] == metric
        assert [row["nick"] for row in body["rows"]] == ["Pilot Two", "Pilot One"], metric
        assert [row["rank"] for row in body["rows"]] == [1, 2], metric
        assert body["direction"] == userstats_actions.LEADERBOARD_DEFAULT_DIRECTION
        assert body["sort"] == metric, "an empty sort orders by the board's own figure"

    for metric, _ in METRICS:
        figure = userstats_actions._RANKINGS[metric].figure
        ran = [norm(statement) for statement, _ in pool.statements
               if f'{norm(figure)} AS "value"' in norm(statement)]
        assert ran, f"the {metric} board never selected its own figure: {pool.queries()}"


# ----------------------------- 15. parity: one seeded pool, five collapsed legacy routes

@pytest.mark.asyncio
async def test_topkills_parity_for_the_kills_board(rows):
    """``metric=kills`` answers ``/topkills``' rows with ``/topkills``' own ranking expression."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)
    async with asgi_client(app) as client:
        response = await client.get(BOARD_PATH, params={"metric": "kills"},
                                    headers={"X-API-Key": API_KEY})
    assert response.status_code == 200, response.text
    modern = response.json()["rows"][0]

    legacy_pool = PoolDouble(answer=board_answers())
    legacy = await LegacyRankings(legacy_pool).topkills(limit=10, offset=0, server_name="")
    old = legacy[0].model_dump()
    assert figure_for_alias(legacy_pool.statements[0][0], 'AS "kills"') == \
        norm(userstats_actions._RANKINGS["kills"].figure)
    assert modern["nick"] == old["nick"]
    assert modern["date"] == old["date"].isoformat()
    assert modern["value"] == old["kills"]


@pytest.mark.asyncio
async def test_topkdr_parity_for_the_kdr_board(rows):
    """``metric=kdr`` answers ``/topkdr``' rows with ``/topkdr``' own ranking expression."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)
    async with asgi_client(app) as client:
        response = await client.get(BOARD_PATH, params={"metric": "kdr"},
                                    headers={"X-API-Key": API_KEY})
    assert response.status_code == 200, response.text
    modern = response.json()["rows"][0]

    legacy_pool = PoolDouble(answer=board_answers())
    legacy = await LegacyRankings(legacy_pool).topkdr(limit=10, offset=0, server_name="")
    old = legacy[0].model_dump()

    assert figure_for_alias(legacy_pool.statements[0][0], 'AS "kdr"') == \
        norm(userstats_actions._RANKINGS["kdr"].figure)
    assert modern["nick"] == old["nick"]
    assert modern["value"] == old["kdr"]


@pytest.mark.asyncio
async def test_leaderboard_parity_for_a_column_only_that_route_ranks(rows):
    """``metric=deaths_pvp`` is one of ``/leaderboard``' own columns — no subset route ranks it."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)
    async with asgi_client(app) as client:
        response = await client.get(BOARD_PATH, params={"metric": "deaths_pvp"},
                                    headers={"X-API-Key": API_KEY})
    assert response.status_code == 200, response.text
    modern = response.json()["rows"][0]

    legacy_pool = PoolDouble(answer=board_answers())
    legacy = await LegacyRankings(legacy_pool).leaderboard("deaths_pvp", "desc", None, 10, 0, None)
    old = legacy.items[0].model_dump()

    assert figure_for_alias(legacy_pool.statements[0][0], 'AS "deaths_pvp"') == \
        norm(userstats_actions._RANKINGS["deaths_pvp"].figure)
    assert modern["nick"] == old["nick"]
    assert modern["value"] == old["deaths_pvp"]


@pytest.mark.asyncio
async def test_trueskill_parity_for_the_trueskill_board(rows):
    """``metric=trueskill`` answers ``/trueskill``' rows with ``/trueskill``' own expression."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)
    async with asgi_client(app) as client:
        response = await client.get(BOARD_PATH, params={"metric": "trueskill"},
                                    headers={"X-API-Key": API_KEY})
    assert response.status_code == 200, response.text
    modern = response.json()["rows"][0]
    board = board_sql(pool)
    assert 'LEFT JOIN trueskill t ON t.player_ucid = p.ucid' in board
    assert "GROUP BY p.ucid, p.name, p.last_seen, t.skill_mu" in board, \
        "the ranked column is read without being grouped, which no database accepts"

    legacy_pool = PoolDouble(answer=board_answers())
    legacy = await LegacyRankings(legacy_pool).trueskill(limit=10, offset=0, server_name="")
    old = legacy[0].model_dump()

    assert figure_for_alias(legacy_pool.statements[0][0], 'AS "TrueSkill"') == \
        norm(userstats_actions._RANKINGS["trueskill"].figure)
    assert modern["nick"] == old["nick"]
    assert modern["value"] == old["TrueSkill"]


@pytest.mark.asyncio
async def test_highscore_parity_for_the_most_efficient_board(rows):
    """``metric=most_efficient_killers`` answers ``/highscore``' "Most Efficient Killers" board."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)
    async with asgi_client(app) as client:
        response = await client.get(BOARD_PATH, params={"metric": "most_efficient_killers"},
                                    headers={"X-API-Key": API_KEY})
    assert response.status_code == 200, response.text
    modern = response.json()["rows"][0]
    board = board_sql(pool)
    assert "HAVING " + norm(userstats_actions._RANKINGS["most_efficient_killers"].figure) + \
        " > 0" in board, board
    assert norm(userstats_actions._LEAGUE_HOUR_BOUND) in board, \
        "the board dropped the hour of flight its legacy route requires"

    legacy_pool = PoolDouble(answer=board_answers())
    legacy = await LegacyRankings(legacy_pool).highscore(server_name="", period="all", limit=10)
    old = legacy.most_efficient_killers[0].model_dump()
    legacy_sql = [statement for statement, _ in legacy_pool.statements
                  if norm(userstats_actions._LEAGUE_KILLS_PER_HOUR) in norm(statement)]
    assert legacy_sql, f"the legacy board never ranked by that figure: {legacy_pool.queries()}"
    assert figure_for_alias(legacy_sql[0], "AS value") == \
        norm(userstats_actions._RANKINGS["most_efficient_killers"].figure)

    assert modern["nick"] == old["nick"]
    assert modern["date"] == old["date"].isoformat()
    assert modern["value"] == float(old["value"])


# ---------------------------------------------------- 16. the board's own refusals and bounds

@pytest.mark.asyncio
async def test_an_unknown_metric_is_400_naming_the_closed_list(rows):
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(BOARD_PATH, params={"metric": "bananas"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.text
    body = response.json()
    assert body["status"] == "error"
    assert "code" not in body, "an unknown metric is a malformed request, not a not-found"
    for metric, _ in METRICS:
        assert metric in body["message"], (metric, body["message"])
    assert body["message"] == userstats_actions.METRIC_REFUSAL.format(
        metrics=", ".join(sorted(userstats_actions._RANKINGS)))
    assert pool.statements == [], f"an unknown metric still ran SQL: {pool.queries()}"


@pytest.mark.asyncio
async def test_an_unknown_sort_and_an_unknown_direction_are_400(rows):
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        bad_sort = await client.get(BOARD_PATH, params={"metric": "kills", "sort": "bananas"},
                                    headers={"X-API-Key": API_KEY})
        bad_way = await client.get(BOARD_PATH,
                                   params={"metric": "kills", "direction": "sideways"},
                                   headers={"X-API-Key": API_KEY})

    assert bad_sort.status_code == 400, bad_sort.text
    assert "kills" in bad_sort.json()["message"]
    assert bad_way.status_code == 400, bad_way.text
    assert bad_way.json()["message"] == userstats_actions.DIRECTION_REFUSAL
    assert pool.statements == [], f"a refused board still ran SQL: {pool.queries()}"



@pytest.mark.asyncio
async def test_a_sort_reorders_the_board_by_another_metric_of_the_same_list(rows):
    """``sort`` states the order, ``metric`` the board: the row set stays the board's own."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(BOARD_PATH, params={"metric": "kdr", "sort": "playtime",
                                                        "direction": "asc"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["metric"] == "kdr" and body["sort"] == "playtime" and body["direction"] == "asc"
    sql = board_sql(pool)
    assert f'{norm(userstats_actions._RANKINGS["playtime"].figure)} asc' in sql, sql
    assert body["rows"][0]["value"] == FIGURE["kdr"][0], \
        "the row still reports the BOARD's figure, not the ordering one"

@pytest.mark.asyncio
async def test_the_board_is_401_without_a_credential_and_200_with_a_key(rows):
    """The PERSONAL class floor: no per-row ``min_auth``, still no anonymous caller."""
    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        anonymous = await client.get(BOARD_PATH)
        keyed = await client.get(BOARD_PATH, headers={"X-API-Key": API_KEY})

    assert anonymous.status_code == 401, anonymous.text
    assert anonymous.json() == {"detail": api_v1.UNAUTHENTICATED}
    assert anonymous.headers["www-authenticate"] == "Bearer"
    assert keyed.status_code == 200, keyed.text


@pytest.mark.asyncio
async def test_an_oversized_board_limit_is_clamped_in_the_statement_that_runs(rows):
    """The ceiling is proven from the recorded statement's own binds, not from the echoed value."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(BOARD_PATH, params={"metric": "kills", "limit": 5000,
                                                       "offset": -9},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["limit"] == userstats_actions.LEADERBOARD_LIMIT_MAX == 200
    assert body["offset"] == 0
    binds = [params for statement, params in pool.statements
             if "JOIN players p ON p.ucid = s.player_ucid" in " ".join(statement.split())]
    assert binds, f"the board never ran: {pool.queries()}"
    assert binds[-1]["limit"] == 200, "the statement was asked for more than the ceiling"
    assert binds[-1]["offset"] == 0, "a negative page start was bound"
    assert "LIMIT %(limit)s OFFSET %(offset)s" in board_sql(pool)


@pytest.mark.asyncio
async def test_the_default_page_and_the_tie_break_are_in_the_statement(rows):
    """A default call asks for 25 rows, and the order ends with a named tie-break, twice alike."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        first = await client.get(BOARD_PATH, headers={"X-API-Key": API_KEY})
        second = await client.get(BOARD_PATH, headers={"X-API-Key": API_KEY})

    assert first.status_code == second.status_code == 200
    assert first.json()["limit"] == userstats_actions.LEADERBOARD_LIMIT == 25
    assert first.json()["metric"] == userstats_actions.LEADERBOARD_METRIC == "playtime"
    statements = [norm(statement) for statement, _ in pool.statements]
    assert len(statements) == 2, statements
    assert statements[0] == statements[1], "two identical calls ordered the board differently"
    assert ", p.name, p.ucid LIMIT %(limit)s OFFSET %(offset)s" in statements[0], statements[0]


@pytest.mark.asyncio
async def test_a_named_server_narrows_the_board_and_a_period_reaches_the_statement(rows):
    pool = PoolDouble(answer=board_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        scoped = await client.get(BOARD_PATH, params={"metric": "deaths", "server_name": "SER-2",
                                                       "period": "week"},
                                  headers={"X-API-Key": API_KEY})
        unknown = await client.get(BOARD_PATH, params={"period": "since-the-dawn-of-time"},
                                   headers={"X-API-Key": API_KEY})

    assert scoped.status_code == 200, scoped.text
    assert scoped.json()["server_name"] == "SER-2"
    assert scoped.json()["period"] == "week"
    ran = [norm(statement) for statement, _ in pool.statements
           if "JOIN players p ON p.ucid = s.player_ucid" in " ".join(statement.split())]
    assert len(ran) == 2, f"the board ran {len(ran)} statements: {pool.queries()}"
    assert "AND m.server_name = %(server_name)s" in ran[0], ran[0]
    assert "s.hop_on >" in ran[0], "the period clause never reached the statement"
    binds = [params for statement, params in pool.statements
             if "JOIN players p ON p.ucid = s.player_ucid" in " ".join(statement.split())]
    assert binds[0]["server_name"] == "SER-2"

    assert unknown.status_code == 200, unknown.text
    assert unknown.json()["period"] == "all", "an unpublished period is served as all, and said so"
    assert "AND 1 = 1" in ran[1], "an unstated period must not add a bound to the statement"
    assert "s.hop_on >" not in ran[1], ran[1]


@pytest.mark.asyncio
async def test_a_database_without_the_session_tables_answers_a_sentence(rows):
    def answer(statement: str, params: Any) -> list:
        if "JOIN players p ON p.ucid = s.player_ucid" in " ".join(statement.split()):
            raise UndefinedTable()
        return board_answers()(statement, params)

    pool = PoolDouble(answer=answer)
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(BOARD_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.text
    body = response.json()
    assert body["status"] == "error"
    assert body["message"] == ("This installation has no statistics: the aggregate views the "
                               "statistics are read from are missing.")


# ------------------------------------------- 17. the /squadrons slice: four shipped reads

#: The tables a database carrying the squadron pages has on top of the statistics views.
SQUADRON_TABLES = STATISTICS_TABLES | frozenset({"squadrons", "credits"})

#: The seeded pool's two squadrons: one flown with two members, one empty and locked. ``members``
#: and ``active_members`` are the site's own two figures; the console's list states the same row.
SEEDED_SQUADRONS = (
    {"id": 3, "name": "Red Devils", "description": "Aggressors", "image_url": "",
     "locked": False, "co_ucid": "2" * 32, "xo_ucid": None, "role": 111, "channel": 222,
     "first_joined": datetime.datetime(2026, 1, 3, 18, 0), "members": 2, "active_members": 2,
     "campaign_points": 700, "co_name": "Pilot Two", "xo_name": ""},
    {"id": 4, "name": "Blue Angels", "description": "", "image_url": "https://example.com/ba.png",
     "locked": True, "co_ucid": None, "xo_ucid": None, "role": None, "channel": None,
     "first_joined": None, "members": 0, "active_members": 0, "campaign_points": 0,
     "co_name": "", "xo_name": ""},
)

#: The seeded roster of squadron 3, in the site's order (playtime, descending).
SEEDED_ROSTER = (
    {"ucid": "2" * 32, "name": "Pilot Two", "last_seen": datetime.datetime(2026, 12, 2, 18, 0),
     "playtime": 32000, "takeoffs": 40, "kills": 900, "deaths": 60},
    {"ucid": UCID, "name": "Pilot One", "last_seen": datetime.datetime(2026, 12, 1, 20, 0),
     "playtime": 12000, "takeoffs": 15, "kills": 300, "deaths": 60},
)

#: The same two pilots' points in the campaign, largest first; their sum is the squadron's 700.
SEEDED_CREDITS = ({"ucid": "2" * 32, "name": "Pilot Two", "points": 500},
                  {"ucid": UCID, "name": "Pilot One", "points": 200})

#: The four paths of the slice, and the keys each answer carries.
SQUADRON_EXPECTED = {
    "/api/v1/squadrons": {"squadrons"},
    "/api/v1/squadrons/3": {"id", "name", "description", "image_url", "members", "active_members",
                            "campaign_points", "rating", "rating_available", "rank", "total",
                            "roster", "credits"},
    "/api/v1/squadrons/3/members": {"squadron_id", "members"},
    "/api/v1/squadrons/3/credits": {"squadron_id", "name", "campaign_id", "campaign", "credits",
                                    "total"},
}

#: The console list statement's own column order, so one seeded row answers both readers.
CONSOLE_COLUMNS = ("id", "name", "description", "image_url", "locked", "co_ucid", "xo_ucid",
                   "role", "channel", "first_joined", "members", "co_name", "xo_name")


def _console_row(entry: dict) -> tuple:
    """One seeded squadron in the console list statement's column order."""
    return tuple(entry[column] for column in CONSOLE_COLUMNS)


def squadron_answers(tables: frozenset = SQUADRON_TABLES) -> Any:
    """``answer(statement, params) -> rows`` for the four squadron reads, over ``statistics_answers``.

    One seeded pool answers the site's reads (the squadron list, its campaign points, its roster, its
    credit split) AND the console's own two statements, so a parity case compares two READERS of the
    same rows rather than two hand-typed answers. The squadrons table is honoured in both halves: a
    database without it has no squadron to list, which is what makes the not-found path real.
    """
    base = statistics_answers()
    present = "squadrons" in tables

    def answer(statement: str, params: Any) -> list:
        sql = " ".join(statement.split())
        bound = params if isinstance(params, dict) else {}
        if "to_regclass" in sql:
            return [{"present": bound.get("name") in tables}]
        if "GROUP BY sm.player_ucid, p.name" in sql:            # the credit split of one squadron
            return [dict(row) for row in SEEDED_CREDITS] if bound.get("squadron_id") == 3 else []
        if "COUNT(DISTINCT sm.player_ucid) AS members" in sql:  # the site's squadron list
            return [dict(row) for row in SEEDED_SQUADRONS] if present else []
        if "FROM squadron_members sm JOIN credits cr" in sql:   # the site's campaign points
            return [{"squadron_id": row["id"], "campaign_points": row["campaign_points"]}
                    for row in SEEDED_SQUADRONS] if present else []
        if "FROM members mb" in sql:                            # the site's roster of one squadron
            return [dict(row) for row in SEEDED_ROSTER] if bound.get("squadron_id") == 3 else []
        if "FROM missionstats mst" in sql:                      # the event stream's air starts
            return []
        if "AND cr.player_ucid = ANY" in sql:                   # the site's credit split
            return [dict(row) for row in SEEDED_CREDITS] if bound.get("ucids") else []
        if "FROM squadrons s LEFT JOIN squadron_members m" in sql:   # the console's squadron list
            return [_console_row(row) for row in SEEDED_SQUADRONS] if present else []
        if "WHERE m.squadron_id = %s ORDER BY p.name NULLS LAST" in sql:  # the console's roster
            wanted = params[0] if isinstance(params, tuple) and params else None
            if wanted != 3:
                return []
            return [(row["ucid"], "CO" if row["ucid"] == "2" * 32 else "", row["name"])
                    for row in SEEDED_ROSTER]
        if "BETWEEN start AND" in sql or "FROM campaigns WHERE name" in sql:
            if bound.get("campaign") == "Ghost":
                return []
            return [{"id": 7, "name": "Summer Campaign 2025"}]
        return base(statement, params)

    return answer


def jsonable(value: Any) -> Any:
    """*value* as it survives the wire: datetimes as ISO strings, the way a parsed answer carries them."""
    return json.loads(json.dumps(value, default=str))


@pytest.mark.asyncio
async def test_every_squadron_row_answers_200_with_its_payload(rows):
    pool = PoolDouble(answer=squadron_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        answers = {path: await client.get(path, headers={"X-API-Key": API_KEY})
                   for path in SQUADRON_EXPECTED}

    for path, response in answers.items():
        assert response.status_code == 200, (path, response.text)
        body = response.json()
        assert body["status"] == "ok", (path, body)
        assert "code" not in body, f"{path} answers an outcome code for an ordinary read"
        missing = SQUADRON_EXPECTED[path] - set(body)
        assert not missing, (path, sorted(missing))

    detail = answers["/api/v1/squadrons/3"].json()
    assert detail["name"] == "Red Devils"
    assert (detail["rank"], detail["total"]) == (1, 2), "the standing is the campaign-points order"
    assert [member["name"] for member in detail["roster"]] == ["Pilot Two", "Pilot One"]
    assert answers["/api/v1/squadrons/3/credits"].json()["total"] == 700


@pytest.mark.asyncio
async def test_each_squadron_row_is_401_without_a_credential_and_200_with_a_key(rows):
    """The PERSONAL class floor on all four rows: a roster carries UCIDs and names."""
    app = mounted(rows, PoolDouble(answer=squadron_answers()))

    async with asgi_client(app) as client:
        anonymous = {path: await client.get(path) for path in SQUADRON_EXPECTED}
        keyed = {path: await client.get(path, headers={"X-API-Key": API_KEY})
                 for path in SQUADRON_EXPECTED}

    for path, response in anonymous.items():
        assert response.status_code == 401, (path, response.status_code, response.text)
        assert response.json() == {"detail": api_v1.UNAUTHENTICATED}, path
        assert response.headers["www-authenticate"] == "Bearer"
    for path, response in keyed.items():
        assert response.status_code == 200, (path, response.text)


@pytest.mark.asyncio
async def test_an_unknown_squadron_id_is_404_and_an_empty_roster_is_200_empty(rows):
    """Existence is asserted by the two reads that can carry it.

    The roster is the SHIPPED read, whose contract is a list: an id nothing carries and a squadron
    with no members are the SAME answer, because a roster is not an absence. The detail and the
    credit split look the squadron up first and answer ``404`` with ``code``, never an empty object.
    """
    app = mounted(rows, PoolDouble(answer=squadron_answers()))

    async with asgi_client(app) as client:
        ghost_detail = await client.get("/api/v1/squadrons/99", headers={"X-API-Key": API_KEY})
        ghost_credits = await client.get("/api/v1/squadrons/99/credits",
                                          headers={"X-API-Key": API_KEY})
        not_a_number = await client.get("/api/v1/squadrons/red-devils",
                                        headers={"X-API-Key": API_KEY})
        empty_roster = await client.get("/api/v1/squadrons/4/members",
                                        headers={"X-API-Key": API_KEY})
        empty_detail = await client.get("/api/v1/squadrons/4", headers={"X-API-Key": API_KEY})

    for response in (ghost_detail, ghost_credits, not_a_number):
        assert response.status_code == 404, response.text
        body = response.json()
        assert body["status"] == "error"
        assert body["code"] == "not_found"
    assert ghost_detail.json()["message"] == "No squadron with id 99."
    assert ghost_credits.json()["message"] == "No squadron with id 99."

    assert empty_roster.status_code == 200, empty_roster.text
    assert empty_roster.json()["members"] == [], "an empty roster is a state, not an absence"
    assert empty_detail.status_code == 200, empty_detail.text
    assert empty_detail.json()["roster"] == []
    assert empty_detail.json()["members"] == 0


@pytest.mark.asyncio
async def test_the_list_and_the_roster_answer_what_the_shipped_actions_answer(rows):
    """Parity: one seeded pool, the row's payload against the action called off the transport."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=squadron_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        listing = await client.get("/api/v1/squadrons", headers={"X-API-Key": API_KEY})
        roster = await client.get("/api/v1/squadrons/3/members", headers={"X-API-Key": API_KEY})

    ctx = context_for(pool)
    direct_list = await userstats_actions.list_squadrons(ctx)
    direct_roster = await userstats_actions.list_squadron_members(ctx, 3)

    assert direct_list.success, direct_list.message
    assert direct_roster.success, direct_roster.message
    assert listing.json()["squadrons"] == jsonable(direct_list.data["squadrons"])
    assert roster.json()["members"] == direct_roster.data["members"]
    assert roster.json()["squadron_id"] == direct_roster.data["squadron_id"]
    assert [row["name"] for row in roster.json()["members"]] == ["Pilot Two", "Pilot One"]


@pytest.mark.asyncio
async def test_the_credit_split_binds_the_campaign_it_serves(rows):
    pool = PoolDouble(answer=squadron_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        running = await client.get("/api/v1/squadrons/3/credits",
                                   headers={"X-API-Key": API_KEY})
        named = await client.get("/api/v1/squadrons/3/credits", params={"campaign": "Ghost"},
                                 headers={"X-API-Key": API_KEY})

    assert running.status_code == 200, running.text
    body = running.json()
    assert (body["campaign_id"], body["campaign"]) == (7, "Summer Campaign 2025")
    assert body["credits"] == jsonable(SEEDED_CREDITS)
    assert body["total"] == 700, "the split's total is the squadron's campaign points"
    ran = [(statement, params) for statement, params in pool.statements
           if "GROUP BY sm.player_ucid, p.name" in " ".join(statement.split())]
    assert ran, f"the split never ran: {pool.queries()}"
    assert ran[-1][1] == {"squadron_id": 3, "campaign_id": 7}

    assert named.status_code == 404, named.text
    assert named.json()["code"] == "not_found"
    assert named.json()["message"] == "No campaign named 'Ghost'."


@pytest.mark.asyncio
async def test_a_database_without_the_squadron_tables_is_not_found_not_an_exception(rows):
    """The CreditSystem plugin is not loaded: no squadron exists, so nothing is served as one."""
    pool = PoolDouble(answer=squadron_answers(tables=STATISTICS_TABLES))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        detail = await client.get("/api/v1/squadrons/3", headers={"X-API-Key": API_KEY})
        credits = await client.get("/api/v1/squadrons/3/credits", headers={"X-API-Key": API_KEY})

    for response in (detail, credits):
        assert response.status_code == 404, response.text
        assert response.json()["code"] == "not_found"


# ------------------------------- 18. the two pilot reads the site has and the API did not

#: The two rows of this slice, as the api module declares them, and the paths a caller asks for.
PILOT_ROWS = {"/players/{ucid}/standing": "get_player_standing",
              "/players/{ucid}/progress": "get_player_progress"}
STANDING_PATH = f"/api/v1/players/{UCID}/standing"
PROGRESS_PATH = f"/api/v1/players/{UCID}/progress"
PILOT_READS = {STANDING_PATH: "get_player_standing", PROGRESS_PATH: "get_player_progress"}

#: The keys ``site_reads.pilot_standing`` puts in its dict.
STANDING_KEYS = {"period", "floor", "size", "place", "value", "sorties", "cuts", "air_starts"}

#: The keys ``site_reads.pilot_progress`` puts in its dict.
PROGRESS_KEYS = {"period", "grain", "buckets", "sorties", "returned", "lost", "unfinished",
                 "aborted", "kills", "kd", "return_rate"}

#: The one row ``site_reads.pilot_standing``'s statement selects: a twelve-pilot cohort with the
#: pilot fifth, and the value at the last place of each band.
SEEDED_STANDING = {"size": 12, "place": 5, "value": 2.5, "sorties": 31,
                   "top10_cut": 1.25, "quarter_cut": 3.0, "half_cut": 1.75}

#: The statement that IS the standing read: its ranking is the board's own K/D, numbered once.
STANDING_SQL_MARK = "ROW_NUMBER() OVER (ORDER BY value DESC, ucid)"


def pilot_answers(tables: frozenset = STATISTICS_TABLES) -> Any:
    """``answer(statement, params) -> rows`` for the two pilot reads, over :func:`statistics_answers`.

    The progress read answers ``[]`` for its two statements (an event stream with no flight in it),
    which is the read's own empty state, not a refusal; the standing statement answers one seeded
    row so the parity pin compares two readers of the same figures.
    """
    base = statistics_answers(tables)

    def answer(statement: str, params: Any) -> list:
        if STANDING_SQL_MARK in " ".join(statement.split()):
            return [dict(SEEDED_STANDING)]
        return base(statement, params)

    return answer


def test_the_two_pilot_reads_are_personal_rows_and_never_agent_tools(rows):
    """Both are ``PERSONAL`` — not a plain ``READ`` — and both state no ``mcp`` for that reason."""
    by_path = {row.path: row for row in rows}

    for path, action in PILOT_ROWS.items():
        row = by_path[path]
        assert (row.method, row.action) == ("GET", action), (path, row)
        assert row.risk is Risk.PERSONAL, f"{path} carries a pilot's own numbers"
        assert row.risk is not Risk.READ, f"{path} is not an anonymous-capable read"
        assert row.mcp is False, "the PERSONAL class is what keeps a person off an agent"
        assert row.min_auth == "", "the PERSONAL class supplies the api-key floor; the row states none"


def test_the_two_pilot_reads_expose_period_and_no_server_scope(rows):
    """The wire shape: ``period`` on the query, the path's ``ucid``, and no ``server_name``."""
    spec = mounted(rows, PoolDouble(answer=pilot_answers())).openapi()

    for path in PILOT_ROWS:
        op = spec["paths"][f"/api/v1{path}"]["get"]
        names = [parameter["name"] for parameter in op["parameters"]]
        assert names == ["ucid", "period"], (path, names)
        assert op["parameters"][1]["schema"]["default"] == "quarter", path
        assert "server_name" not in names, "the site reads take no server scope"


@pytest.mark.asyncio
async def test_the_two_pilot_reads_answer_200_with_the_site_reads_keys(rows):
    pool = PoolDouble(answer=pilot_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        answers = {path: await client.get(path, headers={"X-API-Key": API_KEY})
                   for path in PILOT_READS}

    for path, response in answers.items():
        assert response.status_code == 200, (path, response.text)
        body = response.json()
        assert body["status"] == "ok", (path, body)
        assert "code" not in body, f"{path} answers an outcome code for an ordinary read"
    assert STANDING_KEYS <= set(answers[STANDING_PATH].json())
    assert PROGRESS_KEYS <= set(answers[PROGRESS_PATH].json())
    assert answers[STANDING_PATH].json()["place"] == SEEDED_STANDING["place"]


@pytest.mark.asyncio
async def test_the_standing_row_answers_the_site_reads_own_dict(rows):
    """Parity: the row's payload against ``site_reads.pilot_standing`` called with the same pool."""
    from services.webservice import site_reads

    pool = PoolDouble(answer=pilot_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(STANDING_PATH, params={"period": "quarter"},
                                    headers={"X-API-Key": API_KEY})

    site = types.SimpleNamespace(servers=frozenset({"SER-1", "SER-2"}))
    direct = await site_reads.pilot_standing(site, pool, UCID, "quarter")

    assert response.status_code == 200, response.text
    body = response.json()
    assert jsonable({key: body[key] for key in direct}) == jsonable(direct), \
        "the row and the site read state two different standings for one pilot"
    assert set(direct) == STANDING_KEYS


@pytest.mark.asyncio
async def test_the_period_reaches_the_site_read_on_both_rows(rows, monkeypatch):
    """``period`` is not resolved by the row: the site read receives the caller's own word."""
    from services.webservice import site_reads

    calls: list[tuple[str, str]] = []

    def record(name: str) -> Any:
        async def site_read(site: Any, pool: Any, ucid: Any, period: Any = "quarter") -> dict:
            calls.append((name, period))
            return dict(SEEDED_STANDING)
        return site_read

    monkeypatch.setattr(site_reads, "pilot_standing", record("standing"))
    monkeypatch.setattr(site_reads, "pilot_progress", record("progress"))
    app = mounted(rows, PoolDouble(answer=pilot_answers()))

    async with asgi_client(app) as client:
        for path in PILOT_READS:
            for period in ("quarter", "all"):
                response = await client.get(path, params={"period": period},
                                            headers={"X-API-Key": API_KEY})
                assert response.status_code == 200, (path, response.text)

    assert calls == [("standing", "quarter"), ("standing", "all"),
                     ("progress", "quarter"), ("progress", "all")], calls


@pytest.mark.asyncio
async def test_the_progress_row_refuses_when_the_missionstats_table_is_absent(rows):
    """``pilot_progress`` answers ``None`` without its table: that is a sentence, not ``{}``."""
    pool = PoolDouble(answer=pilot_answers(tables=STATISTICS_TABLES - {"missionstats"}))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(PROGRESS_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.text
    body = response.json()
    assert body["status"] == "error"
    assert body["message"] == "This installation records no mission events."
    assert "buckets" not in body, "the refusal carries no empty payload"


@pytest.mark.asyncio
async def test_a_blank_ucid_is_refused_on_both_pilot_reads_before_any_read(rows):
    pool = PoolDouble(answer=pilot_answers())
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        answers = {path: await client.get(path.replace(UCID, "%20"),
                                          headers={"X-API-Key": API_KEY})
                   for path in PILOT_READS}

    for path, response in answers.items():
        assert response.status_code == 400, (path, response.text)
        body = response.json()
        assert body["status"] == "error", path
        assert body["message"] == "A UCID is required.", path
    assert pool.statements == [], f"a blank UCID still ran SQL: {pool.queries()}"


# ------------------------------------------------------- 9. the sorties read

def sorties_answers(events, kills=(), refuelings=(), log_rows=()):
    """``answer(statement, params) -> rows`` for the sorties read, seeded per statement."""

    def visible(kill: dict) -> bool:
        return (kill["init_id"] != kill.get("target_id")
                and kill["weapon"] != kill["init_type"]
                and kill["target_cat"] is not None
                and kill["target_side"] != "0")

    def answer(statement: str, params: Any) -> list:
        sql = " ".join(statement.split())
        if "DISTINCT server_name FROM missions" in sql:
            return [("SER-1",), ("SER-2",)]
        if "FROM players WHERE ucid" in sql:
            return [{"exists": 1}]
        if "ms.event = ANY(%(events)s::text[])" in sql:
            return list(events)
        if "S_EVENT_KILL" in sql and "target_cat IS NOT NULL" in sql:
            return [kill for kill in kills if visible(kill)]
        if "FROM refuelingstats r" in sql:
            return list(refuelings)
        if "ms.init_id = %(ucid)s OR ms.target_id" in sql:
            return list(log_rows)
        return []

    return answer


SORTIE_BASE = {"mission_id": 7, "init_type": "F-16C_50", "init_side": "2",
               "mission_name": "Mission A", "mission_theatre": "Caucasus",
               "server_name": "SER-1"}
SORTIE_T0 = datetime.datetime(2026, 12, 1, 20, 0)
SORTIE_PATH = f"/api/v1/players/{UCID}/sorties"


def sortie_event(event: str, place: str = "", minutes: int = 0) -> dict:
    return dict(SORTIE_BASE, event=event, place=place,
                time=SORTIE_T0 + datetime.timedelta(minutes=minutes))


@pytest.mark.asyncio
async def test_a_sorties_air_start_then_landing_is_one_rtb_sortie(rows):
    pool = PoolDouble(answer=sorties_answers([
        sortie_event("S_EVENT_BIRTH", place=""),
        sortie_event("S_EVENT_LAND", place="Batumi", minutes=60),
    ]))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(SORTIE_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filtered_total"] == 1
    assert len(body["sorties"]) == 1
    sortie = body["sorties"][0]
    assert sortie["outcome"] == "RTB"
    assert sortie["airstart"] is True
    assert sortie["takeoff_time"] == "2026-12-01T20:00:00"
    assert sortie["arrival"] == "Batumi"


@pytest.mark.asyncio
async def test_a_sorties_takeoff_then_unit_lost_is_shot_down(rows):
    pool = PoolDouble(answer=sorties_answers([
        sortie_event("S_EVENT_TAKEOFF", place="Batumi"),
        sortie_event("S_EVENT_UNIT_LOST", minutes=30),
    ]))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(SORTIE_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filtered_total"] == 1
    assert body["sorties"][0]["outcome"] == "Shot down / lost"
    assert body["sorties"][0]["lost"] is True


@pytest.mark.asyncio
async def test_a_sorties_ramp_sitter_is_not_a_sortie(rows):
    pool = PoolDouble(answer=sorties_answers([sortie_event("S_EVENT_BIRTH", place="Batumi")]))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(SORTIE_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sorties"] == []
    assert body["filtered_total"] == 0


@pytest.mark.asyncio
async def test_a_sorties_kill_predicate_drops_own_weapon_and_neutral_targets(rows):
    kills = [
        {"mission_id": 7, "time": SORTIE_T0 + datetime.timedelta(minutes=15),
         "init_id": UCID, "init_type": "F-16C_50", "weapon": "AIM-120C",
         "target_id": "enemy", "target_side": "1", "target_type": "MiG-29A",
         "target_cat": "Airplanes"},
        {"mission_id": 7, "time": SORTIE_T0 + datetime.timedelta(minutes=20),
         "init_id": UCID, "init_type": "F-16C_50", "weapon": "F-16C_50",
         "target_id": "enemy", "target_side": "1", "target_type": "MiG-29A",
         "target_cat": "Airplanes"},
        {"mission_id": 7, "time": SORTIE_T0 + datetime.timedelta(minutes=25),
         "init_id": UCID, "init_type": "F-16C_50", "weapon": "AIM-120C",
         "target_id": "neutral", "target_side": "0", "target_type": "Civ",
         "target_cat": "Airplanes"},
    ]
    pool = PoolDouble(answer=sorties_answers([
        sortie_event("S_EVENT_TAKEOFF", place="Batumi"),
        sortie_event("S_EVENT_LAND", place="Batumi", minutes=60),
    ], kills=kills))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(SORTIE_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    sortie = response.json()["sorties"][0]
    assert sortie["kill_count"] == 1
    assert len(sortie["kills"]) == 1
    assert sortie["kills"][0]["weapon"] == "AIM-120C"
    kill_sql = [sql for sql in pool.queries()
                if "S_EVENT_KILL" in sql and "target_cat IS NOT NULL" in sql]
    assert len(kill_sql) == 1
    assert "weapon != ms.init_type" in kill_sql[0]
    assert "target_side != '0'" in kill_sql[0]


@pytest.mark.asyncio
async def test_a_sorties_read_runs_no_all_history_scan_and_no_1970_2100_bounds(rows):
    pool = PoolDouble(answer=sorties_answers([
        sortie_event("S_EVENT_TAKEOFF", place="Batumi"),
        sortie_event("S_EVENT_LAND", place="Batumi", minutes=60),
    ]))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(SORTIE_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    statements = pool.queries()
    joined = " ".join(statements)
    assert "1970" not in joined and "2100" not in joined
    missionstats = [sql for sql in statements if "FROM missionstats" in sql]
    assert len(missionstats) == 3, (
        "one boundary query, one kill query and one log query — no second history scan: "
        + str(missionstats))
    for sql in missionstats:
        assert "%(start_time)s::timestamp IS NULL OR" in sql
        assert "%(end_time)s::timestamp IS NULL OR" in sql
    refuel = [sql for sql in statements if "FROM refuelingstats" in sql]
    assert len(refuel) == 1
    assert "%(start_time)s::timestamp IS NULL OR" in refuel[0]
    assert "%(end_time)s::timestamp IS NULL OR" in refuel[0]


# ------------------------------------------ sorties read: the advertised contract

EVENT_KEYS = {"mission_id", "event", "init_id", "init_side", "init_type", "init_cat",
              "target_id", "target_side", "target_type", "target_cat", "weapon", "place",
              "comment", "time"}


@pytest.mark.asyncio
async def test_a_sorties_read_without_missionstats_is_events_unavailable_not_empty(rows):
    def answer(statement: str, params: Any) -> list:
        if "FROM missionstats" in " ".join(statement.split()):
            raise UndefinedTable()
        return sorties_answers([])(statement, params)

    pool = PoolDouble(answer=answer)
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(SORTIE_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.text
    body = response.json()
    assert body["status"] == "error"
    assert body["message"] == "This installation records no mission events."
    assert "sorties" not in body, "the refusal carries no empty payload"


@pytest.mark.asyncio
async def test_a_sorties_read_refuses_unreadable_stamps(rows):
    pool = PoolDouble(answer=sorties_answers([]))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        start = await client.get(SORTIE_PATH, params={"start_time": "not-a-date"},
                                 headers={"X-API-Key": API_KEY})
        end = await client.get(SORTIE_PATH, params={"end_time": "not-a-date"},
                               headers={"X-API-Key": API_KEY})

    for response, name in ((start, "start_time"), (end, "end_time")):
        assert response.status_code == 400, response.text
        body = response.json()
        assert body["status"] == "error"
        assert body["message"] == (f"'{name}' must be an ISO date or timestamp, such as "
                                   "2026-12-01 or 2026-12-01T20:00:00.")
    assert pool.statements == [], f"an unreadable stamp still ran SQL: {pool.queries()}"


@pytest.mark.asyncio
async def test_a_sorties_read_answers_not_found_for_an_unknown_ucid(rows):
    ghost = "f" * 32
    base = sorties_answers([])

    def answer(statement: str, params: Any) -> list:
        if "FROM players WHERE ucid" in " ".join(statement.split()):
            return []
        return base(statement, params)

    pool = PoolDouble(answer=answer)
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(SORTIE_PATH.replace(UCID, ghost),
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 404, response.text
    body = response.json()
    assert body["status"] == "error"
    assert body["code"] == "not_found"
    assert body["message"] == f"No player with UCID {ghost}."


@pytest.mark.asyncio
async def test_a_sorties_page_is_clamped_through_page_and_echoed(rows):
    pool = PoolDouble(answer=sorties_answers([
        sortie_event("S_EVENT_TAKEOFF", place="Batumi"),
        sortie_event("S_EVENT_LAND", place="Batumi", minutes=60),
    ]))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        wide = await client.get(SORTIE_PATH, params={"limit": 5000, "offset": -9},
                                headers={"X-API-Key": API_KEY})
        tiny = await client.get(SORTIE_PATH, params={"limit": 0, "offset": 999999},
                                headers={"X-API-Key": API_KEY})

    assert wide.status_code == 200, wide.text
    assert wide.json()["limit"] == 200, "the page ceiling is 200 whatever the caller asks"
    assert wide.json()["offset"] == 0, "a negative offset starts at the first row"

    assert tiny.status_code == 200, tiny.text
    tiny_body = tiny.json()
    assert tiny_body["limit"] == 1, "a page of zero rows is not an answer"
    assert tiny_body["offset"] == 10_000, "the furthest offset is 10 000"
    assert tiny_body["sorties"] == []
    assert tiny_body["filtered_total"] == 1, "paging happens after the reconstruction count"


@pytest.mark.asyncio
async def test_an_incomplete_sortie_keeps_its_kills_and_kill_count(rows):
    kill = {"mission_id": 7, "time": SORTIE_T0 + datetime.timedelta(minutes=15),
            "init_id": UCID, "init_type": "F-16C_50", "weapon": "AIM-120C",
            "target_id": "enemy", "target_side": "1", "target_type": "MiG-29A",
            "target_cat": "Airplanes"}
    pool = PoolDouble(answer=sorties_answers([
        sortie_event("S_EVENT_TAKEOFF", place="Batumi"),
    ], kills=[kill]))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(SORTIE_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filtered_total"] == 1
    sortie = body["sorties"][0]
    assert sortie["outcome"] == "Incomplete"
    assert sortie["end_time"] is None
    assert sortie["kill_count"] == 1, "an Incomplete flight keeps the kills scored after start"
    assert len(sortie["kills"]) == 1
    assert sortie["kill_count"] == len(sortie["kills"])


@pytest.mark.asyncio
async def test_a_sorties_read_without_refuelingstats_answers_empty_refuelings(rows):
    base = sorties_answers([
        sortie_event("S_EVENT_TAKEOFF", place="Batumi"),
        sortie_event("S_EVENT_LAND", place="Batumi", minutes=60),
    ])

    def answer(statement: str, params: Any) -> list:
        if "FROM refuelingstats" in " ".join(statement.split()):
            raise UndefinedTable()
        return base(statement, params)

    pool = PoolDouble(answer=answer)
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(SORTIE_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filtered_total"] == 1
    assert body["sorties"][0]["refuelings"] == []


@pytest.mark.asyncio
async def test_sortie_events_match_the_events_read_and_carry_no_id(rows):
    log_row = {"id": 987, "mission_id": 7, "event": "S_EVENT_SHOT", "init_id": UCID,
               "init_side": "2", "init_type": "F-16C_50", "init_cat": "Airplanes",
               "target_id": None, "target_side": None, "target_type": None, "target_cat": None,
               "weapon": "AIM-120C", "place": "", "comment": "",
               "time": SORTIE_T0 + datetime.timedelta(minutes=10)}
    pool = PoolDouble(answer=sorties_answers([
        sortie_event("S_EVENT_TAKEOFF", place="Batumi"),
        sortie_event("S_EVENT_LAND", place="Batumi", minutes=60),
    ], log_rows=[log_row]))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(SORTIE_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    events = response.json()["sorties"][0]["events"]
    assert len(events) == 1
    assert "id" not in events[0], "the sortie log row must match /players/{ucid}/events"
    assert set(events[0]) == EVENT_KEYS
    assert events[0]["event"] == "S_EVENT_SHOT"


@pytest.mark.asyncio
async def test_the_event_log_query_is_bounded_to_the_served_pages_missions(rows):
    from plugins.userstats import actions as userstats_actions

    events = []
    for i in range(30):
        mission_id = 100 + i
        base = dict(SORTIE_BASE, mission_id=mission_id)
        start = SORTIE_T0 + datetime.timedelta(hours=i)
        events.append(dict(base, event="S_EVENT_TAKEOFF", place="Batumi", time=start))
        events.append(dict(base, event="S_EVENT_LAND", place="Batumi",
                           time=start + datetime.timedelta(minutes=30)))
    pool = PoolDouble(answer=sorties_answers(events))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        first = await client.get(SORTIE_PATH, headers={"X-API-Key": API_KEY})
        seen = len(pool.statements)
        second = await client.get(SORTIE_PATH, params={"offset": 25},
                                  headers={"X-API-Key": API_KEY})

    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["filtered_total"] == 30
    assert len(first_body["sorties"]) == 25

    def log_statements(slice_: list) -> list:
        return [(statement, params) for statement, params in slice_
                if "mission_id = ANY(%(mission_ids)s::int[])" in " ".join(statement.split())]

    page_one = log_statements(pool.statements[:seen])
    assert len(page_one) == 1, f"one bounded log query for the page: {pool.queries()}"
    sql, bound = page_one[0]
    assert "ms.mission_id = ANY(%(mission_ids)s::int[])" in " ".join(sql.split())
    assert "LIMIT %(limit)s" in " ".join(sql.split())
    assert bound["mission_ids"] == sorted({100 + i for i in range(5, 30)})
    assert all(mission_id >= 105 for mission_id in bound["mission_ids"]), \
        "only the first page's mission ids are bound"
    assert bound["limit"] == userstats_actions.SORTIE_LOG_MAX

    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body["filtered_total"] == 30
    assert len(second_body["sorties"]) == 5
    page_two = log_statements(pool.statements[seen:])
    assert len(page_two) == 1
    assert page_two[0][1]["mission_ids"] == sorted({100 + i for i in range(0, 5)})

