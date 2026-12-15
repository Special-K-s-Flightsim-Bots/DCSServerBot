"""The ``/api/v1`` player reads — search, profile, statistics — through the real v1 surface.

Every test mounts the NINE discovered ``plugins.userstats.api`` rows the way the bot's own mount
takes them, calls them through the ASGI client with an api key, and runs the shipped actions against
a pool double that records every statement it is asked to run.

Pinned:

* the three ``/players`` rows the discovery yields, each ``personal``, each ``mcp=False``, each
  stating no per-row ``min_auth`` (the class supplies the floor);
* a search with no selector answers 400 and names ``nick``, ``ucid`` and ``discord_id`` — with a
  valid key presented, because the selector rule is not an auth rule;
* the search statement carries its own ``LIMIT``, ``limit`` defaults to 25 and ``limit=1000`` is
  served 200 rather than obeyed, and ``offset`` is held to a 0..``PLAYER_SEARCH_OFFSET_MAX`` page
  bound at BOTH ends;
* a ``discord_id`` that is not a digits-only snowflake is a 400 naming that shape, while a
  well-formed id nobody carries stays a 404 ``not_found``;
* an unknown UCID — and a selector that matches nothing — answers 404 with ``code: not_found``;
* the numbers on ``/players/{ucid}/stats`` equal the legacy ``/stats`` reader's for the same UCID,
  compared against the legacy reader's OWN output (``RestAPI.stats`` → ``PlayerStats.model_dump``),
  never against a hand-typed expectation;
* the per-airframe rows carry the K/D the legacy ``kdrByModule`` states for the same module;
* a database without the statistics tables answers a sentence a client can show, never a 500.
"""
from __future__ import annotations

import datetime
import logging
import re
import sys
import types
from typing import Any, cast

import pytest
from fastapi import FastAPI

import core.actions as actions_module
from conftest import asgi_client
from core.action_surface import Risk, endpoint_rows, register_endpoint, reset_endpoints
from core.actions import ActionContext, discover_actions
from plugins.restapi.commands import RestAPI
from test_userstats_api_v1 import API_KEY, PoolDouble, mounted

#: the three player rows, in the order ``plugins/userstats/api.py`` declares them
DECLARED = [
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
]

UCID = "0" * 31 + "1"
OTHER_UCID = "0" * 31 + "2"

#: The figures ONE pilot's rows hold. Both readers answer from these, so the equality this file
#: pins is "the same stored numbers produce the same answer", not "two statements look alike".
STORED: dict[str, int] = {
    "playtime": 72000,
    "sessions": 12,
    "missions": 5,
    "kills": 120,
    "kills_pvp": 30,
    "kills_planes": 10,
    "kills_helicopters": 4,
    "kills_ships": 2,
    "kills_sams": 6,
    "kills_ground": 8,
    "deaths": 20,
    "deaths_pvp": 5,
    "deaths_planes": 12,
    "deaths_helicopters": 3,
    "deaths_ships": 1,
    "deaths_sams": 2,
    "deaths_ground": 2,
    "takeoffs": 40,
    "landings": 35,
    "ejections": 2,
    "crashes": 6,
    "teamkills": 1,
}

#: The columns the LEGACY ``/stats`` reader selects, which is the overlap the equality is pinned on.
LEGACY_COLUMNS: tuple[str, ...] = (
    "playtime", "kills", "deaths", "kills_pvp", "deaths_pvp", "kills_sams", "kills_ships",
    "kills_ground", "kills_planes", "kills_helicopters", "deaths_sams", "deaths_ships",
    "deaths_ground", "deaths_planes", "deaths_helicopters", "takeoffs", "landings",
    "ejections", "crashes", "teamkills",
)

#: The per-airframe rows: the two modules the legacy ``killsByModule`` / ``kdrByModule`` list.
AIRCRAFT = [
    {"aircraft": "F-14B", "playtime": 50000, "sessions": 8, "kills": 40, "deaths": 10},
    {"aircraft": "F/A-18C", "playtime": 22000, "sessions": 4, "kills": 12, "deaths": 8},
]

SERVERS = [
    {"server_name": "SER-1", "playtime": 60000, "sessions": 9, "kills": 100, "deaths": 15},
    {"server_name": "SER-2", "playtime": 12000, "sessions": 3, "kills": 20, "deaths": 5},
]


# ------------------------------------------------------------------------------- test doubles

def answers(*, identity=True, search=None, statistics=True) -> Any:
    """``answer(statement, params) -> rows`` for every statement these reads can run.

    ``identity`` decides whether the ``players`` row exists, ``search`` what the search answers
    (``None`` means two matches), and ``statistics`` whether the aggregate statements answer or
    raise ``UndefinedTable``.
    """
    from psycopg.errors import UndefinedTable

    matches = [{"ucid": UCID, "nick": "Pilot One", "discord_id": 4711,
                "last_seen": datetime.datetime(2026, 12, 1, 20, 0)},
               {"ucid": OTHER_UCID, "nick": "Pilot Two", "discord_id": -1, "last_seen": None}]
    if search is not None:
        matches = search

    def answer(statement: str, params: Any) -> list:
        sql = " ".join(statement.split())
        bound = params if isinstance(params, dict) else {}
        if "DISTINCT server_name FROM missions" in sql:
            return [("SER-1",), ("SER-2",)]
        if "FROM players p WHERE p.ucid" in sql:
            if not identity:
                return []
            return [{"ucid": UCID, "name": "Pilot One", "discord_id": 4711,
                     "first_seen": datetime.datetime(2024, 1, 2, 9, 0),
                     "last_seen": datetime.datetime(2026, 12, 1, 20, 0)}]
        if "FROM players p WHERE (" in sql:
            return list(matches)
        if "COUNT(DISTINCT s.mission_id)" in sql:
            if not statistics:
                raise UndefinedTable()
            return [dict(STORED)]
        if ") AS present" in sql:
            if not statistics:
                raise UndefinedTable()
            return [{"present": True}]
        if "s.slot AS aircraft" in sql:
            if not statistics:
                raise UndefinedTable()
            return [dict(row) for row in AIRCRAFT]
        if "m.server_name AS server_name," in sql and "FROM statistics s" in sql:
            if not statistics:
                raise UndefinedTable()
            return [dict(row) for row in SERVERS]
        # ---- the legacy /stats reader's own statements --------------------------------
        if "FROM mv_statistics s WHERE s.player_ucid" in sql:
            return [{key: STORED[key] for key in LEGACY_COLUMNS}]
        if 'SELECT slot AS "module", SUM(kills) AS "kills"' in sql:
            return [{"module": row["aircraft"], "kills": row["kills"]} for row in AIRCRAFT]
        if "CASE WHEN SUM(deaths) = 0" in sql:
            return [{"module": row["aircraft"],
                     "kdr": round(row["kills"] / row["deaths"], 2)} for row in AIRCRAFT]
        return []

    return answer


class LegacyStats(RestAPI):
    """The legacy ``/stats`` reader, with its name resolution replaced by a fixed UCID.

    Only the resolver is replaced: the statement, the K/D arithmetic and the ``PlayerStats`` model
    are the shipped ones, which is what makes this the reader's OWN output rather than a second
    reading of the same columns.
    """

    def __init__(self, pool, ucid: str) -> None:
        self.apool = pool
        self.ucid = ucid
        self.log = logging.getLogger("tests.legacy.stats")
        self.bot = cast(Any, types.SimpleNamespace(servers={}))
        self.bus = cast(Any, types.SimpleNamespace(node=types.SimpleNamespace(instances={})))

    async def get_ucid(self, nick: str, date: Any = None) -> Any:  # type: ignore[override]
        return self.ucid

    async def legacy_stats(self) -> Any:
        """The reader's own ``/stats`` answer, with no ``Form`` default left in play.

        ``RestAPI.stats`` declares every parameter with a ``Form`` default, and a ``Form`` object is
        truthy: calling it without ``last_session`` takes the single-session branch. The all-time
        read — the one whose columns this surface answers — is stated explicitly here.
        """
        return await self.stats(nick="", date=None, server_name=None, last_session=False)


# ---------------------------------------------------------------------------------- the harness


@pytest.fixture
def rows():
    """The userstats plugin's nine rows through the REAL discovery path, with state restored."""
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


def app_for(rows, pool: PoolDouble) -> FastAPI:
    """An app carrying the discovered rows, mounted the way the bot mounts them."""
    return mounted(rows, pool)


def context_for(pool: PoolDouble) -> ActionContext:
    """A machine context (the v1 guard's own scope) for calling an action off the transport."""
    import plugins.restapi.api_v1 as api_v1

    ctx = ActionContext(node=types.SimpleNamespace(apool=pool),
                        bus=types.SimpleNamespace(servers={}))
    ctx._transport = api_v1.TRANSPORT_PLUGIN
    ctx._scope = api_v1.MACHINE_SCOPE
    ctx._audit_user = "[api:key/test]"
    return ctx


def statements(pool: PoolDouble) -> list[str]:
    """The statements a pool ran, normalised, so an assertion reads like one."""
    return pool.queries()


# ------------------------------------------------- 1. what the discovery yields: personal, no tools

def test_the_three_player_rows_are_personal_and_never_agent_tools(rows):
    players = [row for row in rows if row.path == "/players" or row.path.startswith("/players/")]

    assert [(row.method, row.path, row.action) for row in players] == DECLARED
    assert [row.risk for row in players] == [Risk.PERSONAL] * len(DECLARED), \
        "every payload carries a player's name, UCID and Discord link"
    assert [row.mcp for row in players] == [False] * len(DECLARED), \
        "a person's identity is not handed to an agent"
    assert [row.min_auth for row in players] == [""] * len(DECLARED), \
        "the PERSONAL class supplies the api-key floor; the row states none"


# --------------------------------------------------------- 2. the selector rule: 400, and no load

@pytest.mark.asyncio
async def test_a_search_with_no_selector_is_400_and_names_the_three(rows):
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/players", headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.text
    body = response.json()
    assert body["status"] == "error"
    for selector in ("nick", "ucid", "discord_id"):
        assert selector in body["message"], (selector, body["message"])
    assert "code" not in body, "a domain refusal is an ordinary 400, not a not-found"
    assert pool.statements == [], f"a load was attempted without a selector: {statements(pool)}"


@pytest.mark.asyncio
async def test_a_valid_key_with_no_selector_still_refuses(rows):
    """The selector rule is about the query, not about the credential: the key changes nothing."""
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        with_key = await client.get("/api/v1/players", headers={"X-API-Key": API_KEY})
        without = await client.get("/api/v1/players")

    assert with_key.status_code == 400
    assert without.status_code == 401, "the class floor still refuses an anonymous caller"


# ---------------------------------------------------- 3. the search: one page, its own LIMIT

@pytest.mark.asyncio
async def test_the_search_returns_a_page_and_the_statement_carries_its_limit(rows):
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/players", params={"nick": "Pil"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["limit"] == 25 and body["offset"] == 0
    assert [entry["ucid"] for entry in body["players"]] == [UCID, OTHER_UCID]
    assert body["players"][1]["discord_id"] is None, "an unlinked player states null, not -1"
    assert body["players"][1]["last_seen"] is None
    assert body["players"][0]["last_seen"] == "2026-12-01T20:00:00"

    search = [sql for sql in statements(pool) if "FROM players p WHERE (" in sql]
    assert len(search) == 1, f"the search ran {len(search)} statements"
    assert "LIMIT %(limit)s OFFSET %(offset)s" in search[0], search[0]
    bound = [params for sql, params in pool.statements
             if "FROM players p WHERE (" in " ".join(sql.split())][0]
    assert bound["limit"] == 25, bound
    assert bound["pattern"] == "%pil%", "a bound, lower-cased, substring pattern"
    # what a real driver demands: one bound value per placeholder, and no extra key left over
    assert set(re.findall(r"%\((\w+)\)s", search[0])) == set(bound), (search[0], sorted(bound))


@pytest.mark.asyncio
async def test_an_over_large_limit_is_clamped_not_obeyed(rows):
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/players", params={"nick": "Pil", "limit": 1000},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    assert response.json()["limit"] == 200, "the row bounds the page; the caller may not widen it"
    bound = [params for sql, params in pool.statements
             if "FROM players p WHERE (" in " ".join(sql.split())][0]
    assert bound["limit"] == 200
    assert len(response.json()["players"]) <= 200


@pytest.mark.asyncio
async def test_an_over_large_offset_is_served_the_ceiling_not_obeyed(rows):
    """The page START is bounded too, and the pin is the value the statement bound."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/players",
                                    params={"nick": "Pil", "offset": 10 ** 9},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    ceiling = userstats_actions.PLAYER_SEARCH_OFFSET_MAX
    assert ceiling == 10_000, "the offset bound is a page bound, not a dump"
    assert response.json()["offset"] == ceiling
    bound = [params for sql, params in pool.statements
             if "FROM players p WHERE (" in " ".join(sql.split())][0]
    assert bound["offset"] == ceiling, bound


@pytest.mark.asyncio
async def test_a_negative_offset_is_clamped_to_the_first_page(rows):
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/players", params={"nick": "Pil", "offset": -5},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    bound = [params for sql, params in pool.statements
             if "FROM players p WHERE (" in " ".join(sql.split())][0]
    assert bound["offset"] == 0, bound


@pytest.mark.asyncio
async def test_a_malformed_discord_id_is_a_400_naming_the_shape(rows):
    """Not an id at all is a malformed REQUEST: 400, no ``not_found``, and no statement run."""
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/players", params={"discord_id": "abc"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.text
    body = response.json()
    assert body["status"] == "error"
    assert "code" not in body, "a malformed request is not a not-found"
    assert "snowflake" in body["message"], body["message"]
    assert "digits" in body["message"], body["message"]
    assert pool.statements == [], f"a malformed selector still ran SQL: {statements(pool)}"


@pytest.mark.asyncio
async def test_the_at_selector_restricts_a_former_name_to_the_date_it_applied_on(rows):
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/players",
                                    params={"nick": "Pil", "at": "2024-03-01"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    sql, bound = [entry for entry in pool.statements
                  if "FROM players p WHERE (" in " ".join(entry[0].split())][0]
    assert "h.time >= %(at)s::timestamp" in " ".join(sql.split()), sql
    assert bound["at"] == datetime.datetime(2024, 3, 1), bound


@pytest.mark.asyncio
async def test_at_without_a_name_states_nothing_and_binds_nothing(rows):
    """``at`` restricts the NAME match only: an identity selector carries no date."""
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/players",
                                    params={"ucid": UCID, "at": "2024-03-01"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    sql, bound = [entry for entry in pool.statements
                  if "FROM players p WHERE (" in " ".join(entry[0].split())][0]
    assert "h.time >=" not in " ".join(sql.split()), sql
    assert "at" not in bound, bound
    assert set(re.findall(r"%\((\w+)\)s", sql)) == set(bound), (sql, sorted(bound))


@pytest.mark.asyncio
async def test_an_unreadable_at_is_a_typed_refusal(rows):
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/players", params={"nick": "Pil", "at": "last tuesday"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.text
    assert "ISO date" in response.json()["message"]
    assert pool.statements == [], f"an unreadable bound still ran SQL: {statements(pool)}"


@pytest.mark.asyncio
async def test_a_selector_that_matches_nothing_is_404_not_found(rows):
    pool = PoolDouble(answer=answers(search=[]))
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        by_name = await client.get("/api/v1/players", params={"nick": "Nobody"},
                                   headers={"X-API-Key": API_KEY})
        by_ucid = await client.get("/api/v1/players", params={"ucid": OTHER_UCID},
                                   headers={"X-API-Key": API_KEY})
        by_link = await client.get("/api/v1/players", params={"discord_id": 999},
                                   headers={"X-API-Key": API_KEY})

    for response in (by_name, by_ucid, by_link):
        assert response.status_code == 404, response.text
        assert response.json()["code"] == "not_found", response.text
    assert "Nobody" in by_name.json()["message"]
    assert OTHER_UCID in by_ucid.json()["message"]
    assert "999" in by_link.json()["message"]


# --------------------------------------------------------- 4. an unknown UCID: 404, both rows

@pytest.mark.asyncio
async def test_an_unknown_ucid_is_404_not_found_on_both_rows(rows):
    pool = PoolDouble(answer=answers(identity=False))
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        profile = await client.get(f"/api/v1/players/{UCID}", headers={"X-API-Key": API_KEY})
        stats = await client.get(f"/api/v1/players/{UCID}/stats", headers={"X-API-Key": API_KEY})

    for response in (profile, stats):
        assert response.status_code == 404, response.text
        body = response.json()
        assert body["code"] == "not_found", body
        assert body["status"] == "error"
        assert UCID in body["message"]


# ------------------------------------------------------------- 5. the profile: identity + servers

@pytest.mark.asyncio
async def test_the_profile_answers_the_identity_and_the_per_server_break_down(rows):
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/players/{UCID}", headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ucid"] == UCID
    assert body["nick"] == "Pilot One"
    assert body["discord_id"] == 4711
    assert body["first_seen"] == "2024-01-02T09:00:00"
    assert body["last_seen"] == "2026-12-01T20:00:00"
    assert [entry["server_name"] for entry in body["servers"]] == ["SER-1", "SER-2"]
    assert body["servers"][0]["playtime"] == 60000
    assert body["servers"][0]["kd_ratio"] == round(100 / 15, 2)


@pytest.mark.asyncio
async def test_a_database_without_the_statistics_tables_answers_an_empty_break_down(rows):
    """The identity exists, so the profile is a success — with nothing to break down."""
    pool = PoolDouble(answer=answers(statistics=False))
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/players/{UCID}", headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    assert response.json()["nick"] == "Pilot One"
    assert response.json()["servers"] == []


# ----------------------------------- 6. the statistics equal the legacy /stats reader's answer

@pytest.mark.asyncio
async def test_the_statistics_equal_the_legacy_stats_reader_for_the_same_ucid(rows):
    """The pin compares two READERS, not two literals: legacy output vs the v1 payload."""
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/players/{UCID}/stats",
                                    headers={"X-API-Key": API_KEY})
    assert response.status_code == 200, response.text
    modern = response.json()["totals"]

    legacy_pool = PoolDouble(answer=answers())
    legacy = await LegacyStats(legacy_pool, UCID).legacy_stats()
    old = legacy.model_dump()

    # every legacy column the v1 surface answers, by its v1 name — the exhaustive overlap
    for column in LEGACY_COLUMNS:
        assert modern[column] == old[column], (column, modern[column], old[column])
    assert modern["kd_ratio"] == float(old["kdr"])
    assert modern["pvp_kd_ratio"] == float(old["kdr_pvp"])
    # the one figure the legacy reader states as a ratio only: the PvE split it never named
    assert modern["kills_pve"] == old["kills"] - old["kills_pvp"]


@pytest.mark.asyncio
async def test_the_per_airframe_rows_carry_the_legacy_module_kdr(rows):
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/players/{UCID}/stats",
                                    headers={"X-API-Key": API_KEY})
    modern = response.json()["per_aircraft"]

    legacy_pool = PoolDouble(answer=answers())
    old = (await LegacyStats(legacy_pool, UCID).legacy_stats()).model_dump()

    kills_by_module = {entry["module"]: entry["kills"] for entry in old["killsByModule"]}
    by_module = {entry["module"]: entry for entry in old["kdrByModule"]}
    assert [row["aircraft"] for row in modern] == [row["aircraft"] for row in AIRCRAFT]
    for row in modern:
        assert row["kills"] == kills_by_module[row["aircraft"]], row
        assert row["kd_ratio"] == float(by_module[row["aircraft"]]["kdr"]), row


@pytest.mark.asyncio
async def test_the_statistics_answer_the_period_and_the_server_narrowing(rows):
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/players/{UCID}/stats",
                                    params={"period": "week", "server_name": "SER-2"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["period"] == "week", "the answer states the period it served"
    assert body["ucid"] == UCID
    assert body["found"] is True
    binds = [params.get("servers") for _, params in pool.statements if isinstance(params, dict)]
    assert ["SER-2"] in binds, f"the read did not bind the named server: {binds}"
    periods = [sql for sql in statements(pool) if "COUNT(DISTINCT s.mission_id)" in sql]
    assert "s.hop_on >" in periods[0], "the period clause never reached the statement"


@pytest.mark.asyncio
async def test_an_unknown_period_is_served_as_all_and_says_so(rows):
    pool = PoolDouble(answer=answers())
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/players/{UCID}/stats",
                                    params={"period": "since-the-dawn-of-time"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    assert response.json()["period"] == "all"


# ------------------------------------------------- 7. a database without the statistics tables

@pytest.mark.asyncio
async def test_the_statistics_answer_a_sentence_not_an_exception_without_the_tables(rows):
    pool = PoolDouble(answer=answers(statistics=False))
    app = app_for(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/players/{UCID}/stats",
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 400, response.text
    body = response.json()
    assert body["status"] == "error"
    assert body["message"] == ("This installation has no statistics: the aggregate views the "
                               "statistics are read from are missing.")


# ------------------------------------------------------------ 8. the actions off the transport

@pytest.mark.asyncio
async def test_the_action_refuses_a_selectorless_search_itself(rows):
    """Calling the action directly answers the same refusal the route does."""
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=answers())
    result = await userstats_actions.find_players(context_for(pool))

    assert result.success is False
    assert result.code == ""
    assert "nick" in result.message and "ucid" in result.message
    assert "discord_id" in result.message
    assert pool.statements == []


@pytest.mark.asyncio
async def test_the_action_answers_a_malformed_discord_id_as_a_plain_refusal(rows):
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=answers())
    result = await userstats_actions.find_players(context_for(pool), discord_id="abc")

    assert result.success is False
    assert result.code == "", "a malformed selector is the action's own 400, not a not_found"
    assert "snowflake" in result.message
    assert pool.statements == []


@pytest.mark.asyncio
async def test_the_action_answers_not_found_for_an_unknown_ucid_itself(rows):
    from plugins.userstats import actions as userstats_actions

    pool = PoolDouble(answer=answers(identity=False))
    result = await userstats_actions.get_player_stats(context_for(pool), ucid=UCID)

    assert result.success is False
    assert result.code == "not_found"
    assert UCID in result.message
