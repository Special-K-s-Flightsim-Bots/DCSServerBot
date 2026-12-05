"""The RestAPI's site statistics routes (``/stats/...``), over HTTP.

The routes serve the figures ``services/webservice/site_reads.py`` computes for the public site, scoped
to every server the database knows or to one ``server_name``. Two layers are pinned here:

* THE ROUTES — auth, scope and errors. The ``site_reads`` functions are replaced by recorders, so a test
  states which server set each read received and what the route made of its answer: an API key is
  required even on the loopback interface, ``server_name`` narrows the scope to one server (an alias
  resolves, an unknown name is a 404), and a read that answers "nothing" is a 404, never an empty 200.
* THE CONTRACT — the REAL ``site_reads`` functions run over a stub pool that answers each statement with
  rows of the shape the database gives, and the route's response model must accept what they return.
  A field the model types wrongly (an int that is a float, a key the read does not carry) fails here,
  not on the first request in production.

NOTHING HERE RUNS AGAINST A DATABASE: the stub pool answers by statement substring.
"""
from __future__ import annotations

import logging
import types
from datetime import datetime
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.errors import UndefinedTable

from core import DEFAULT_TAG
from plugins.restapi.commands import RestAPI
from services.webservice import site_reads

KEY = "the-api-key"
HEADERS = {"X-API-Key": KEY}
UCID = "aabbccddeeffgghhiiffkk1234567890"
#: the servers with a recorded mission: one live, one retired (no longer configured)
DB_SERVERS = ("VEAF Training", "VEAF Retired")


# --------------------------------------------------------------------------- the stub database

class _Cursor:
    """Both cursor shapes the routes meet: site_reads' async iterator, and the scope's fetch calls."""

    def __init__(self, pool: "StubPool"):
        self._pool = pool
        self._rows: list = []

    async def execute(self, statement, params=None):
        self._pool.calls.append((statement, params))
        self._rows = list(self._pool.answer(statement, params))
        return self

    async def fetchall(self):
        return self._rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        self._iter = iter(self._rows)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration from None


class _Connection:
    def __init__(self, pool: "StubPool"):
        self._pool = pool

    def cursor(self, **_kwargs):
        return _Cursor(self._pool)

    async def execute(self, statement, params=None):
        return await _Cursor(self._pool).execute(statement, params)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


NOW = datetime(2026, 12, 1, 20, 40, 3)


def _pilot_row(**extra) -> dict:
    return {"ucid": UCID, "name": "Player1", **extra}


#: (substring, rows) in the order they are tried; the first match answers. The rows carry the columns
#: and the Python types psycopg hands back for each statement.
RULES: list[tuple[str, list[dict]]] = [
    ("to_regclass", [{"present": True}]),
    # community and activity
    ("AS known_pilots", [{"known_pilots": 3, "total_playtime": 7200, "avg_session": 1800, "sessions": 4,
                          "sorties": 5, "missions_flown": 2, "active_this_week": 2, "active_last_week": 1}]),
    ("FROM mv_site_air_starts\n WHERE", [{"week": "2026-W48", "air_starts": 2}]),
    ("AS pilots,", [{"week": "2026-W48", "playtime": 3600, "pilots": 2, "sorties": 3}]),
    ("GROUP BY hour", [{"hour": 20, "seconds": 3600, "sessions": 2}]),
    ("GROUP BY dow", [{"dow": 3, "seconds": 3600, "sessions": 2}]),
    ("FROM mv_site_aircraft", [{"slot": "F-16C_50", "playtime": 3600}]),
    ("FROM mv_statistics", [{"slot": "F-16C_50", "sessions": 2}]),
    # squadrons (before the generic mv_site_pilot_totals rule: the roster reads it too)
    ("sm.squadron_id = %(squadron_id)s", [_pilot_row(last_seen=NOW, playtime=3600, takeoffs=3, kills=4,
                                                     deaths=2)]),
    ("AS active_members", [{"id": 3, "name": "Blue Flag", "description": None, "image_url": None,
                            "members": 2, "active_members": 1}]),
    ("AS campaign_points", [{"squadron_id": 3, "campaign_points": 120}]),
    ("AS mu_total", [{"squadron_id": 3, "members": 2, "mu_total": 50.0, "sigma_sq_total": 69.4}]),
    ("JOIN campaigns_servers cs ON cs.campaign_id = cr.campaign_id", [{"ucid": UCID, "points": 120}]),
    # pilot progress (before the per-server rule: it selects m.server_name too)
    ("ms.event AS event", []),
    ("SELECT ms.time AS time", []),
    # pilot standing, then the leaderboard
    ("ranked AS", [{"size": 12, "place": 3, "value": 2.5, "sorties": 14, "top10_cut": 1.1,
                    "quarter_cut": 2.0, "half_cut": 1.4}]),
    ("mv_site_pilot_totals", [_pilot_row(value=7200, aircraft="F-16C_50", playtime=7200, sorties=5,
                                         landings=4, kills=4, pvp=0, crashes=1, ejections=0)]),
    # pilot profile
    ("WHERE p.ucid = %(ucid)s", [_pilot_row(discord_id=123456789012345678)]),
    ("p.discord_id = %(discord_id)s", [{"ucid": "11112222333344445555666677778888", "name": "Player1-alt"}]),
    ("AS teamkills", [{"playtime": 7200, "sessions": 4, "kills": 4, "pvp": 0, "deaths": 2, "teamkills": 0,
                       "takeoffs": 5, "landings": 4, "crashes": 1, "ejections": 0, "kills_planes": 2,
                       "kills_helicopters": 0, "kills_ground": 2, "kills_sams": 0, "deaths_pvp": 0}]),
    ("s.slot AS aircraft", [{"aircraft": "F-16C_50", "playtime": 7200, "sessions": 4}]),
    ("m.server_name AS server_name", [{"server_name": "VEAF Training", "playtime": 7200, "sessions": 4}]),
    ("s.hop_on, s.hop_off", [{"hop_on": NOW, "hop_off": None, "slot": "F-16C_50", "server_name": "VEAF Training",
                              "mission_name": "Training", "playtime": 600}]),
    ("mst.init_id = ANY", [{"ucid": UCID, "air_starts": 6}]),
    ("UNION", [{"skill_mu": 25.0, "skill_sigma": 8.3, "time": NOW}]),
    ("FROM trueskill", [{"skill_mu": 25.0, "skill_sigma": 8.3, "time": NOW}]),
    # carrier
    ("PARTITION BY t.player_ucid", [{"ucid": UCID, "time": NOW, "grade": "OK", "night": False, "points": 4,
                                     "wire": 3, "unit_type": "FA-18C_hornet", "ordinal": 1}]),
    ("SELECT DISTINCT t.unit_type", [{"unit_type": "FA-18C_hornet"}]),
    ("WITH ordered AS", [{"name": "Player1", "traps": 1, "perfect": 0, "night": 0, "average_points": 4.0,
                          "last_trap": NOW, "wires": 1, "streak": 1}]),
    ("t.comment AS comment", [{"id": 811, "time": NOW, "unit_type": "FA-18C_hornet", "grade": "OK", "points": 4,
                               "wire": 3, "night": False, "comment": "(LUL)X"}]),
    ("SELECT t.id AS id", [{"id": 811}]),
    ("AS average_points", [_pilot_row(traps=1, average_points=4.0, perfect=0, night=0, last_trap=NOW)]),
]


class StubPool:
    """Answers every statement by :data:`RULES`; the scope's statements by :data:`DB_SERVERS`."""

    def __init__(self, servers=DB_SERVERS):
        self.servers = tuple(servers)
        self.calls: list[tuple[str, Any]] = []

    def connection(self):
        return _Connection(self)

    def answer(self, statement: str, params: Any) -> list:
        if statement.startswith("SELECT DISTINCT server_name FROM missions"):
            return [(name,) for name in self.servers]
        if statement.startswith("SELECT 1 FROM missions"):
            return [(1,)] if params[0] in self.servers else []
        for needle, rows in RULES:
            if needle in statement:
                return [dict(row) for row in rows]
        return []

    def scoped_servers(self) -> set[tuple[str, ...]]:
        """Every server array a site_reads statement was bound to."""
        return {tuple(params["servers"]) for _, params in self.calls
                if isinstance(params, dict) and "servers" in params}


# --------------------------------------------------------------------------- the plugin

def make_api(pool: StubPool, config: dict | None = None) -> tuple[TestClient, RestAPI]:
    """The RestAPI plugin without a bot, its real ``register_routes`` run on a bare app."""
    api = object.__new__(RestAPI)
    api.locals = {DEFAULT_TAG: config if config is not None else {"auth": {"api_key": KEY}}}
    api.log = logging.getLogger("tests.restapi.site_stats")
    api.app = FastAPI()
    api.router = None
    # set by RestAPI.__init__, which object.__new__ skips: what register_routes appended to the app
    api._included = []
    api._included_v1 = []
    api.eventlistener = None
    api._config = {}
    api.__cog_name__ = "RestAPI"
    api.apool = pool
    live = types.SimpleNamespace(name="VEAF Training")
    api.bot = cast(Any, types.SimpleNamespace(servers={"VEAF Training": live, "VEAF New": live}))
    api.bus = cast(Any, types.SimpleNamespace(node=types.SimpleNamespace(
        instances={"training": types.SimpleNamespace(server=live)})))
    api.node = cast(Any, types.SimpleNamespace(plugins=[]))
    api.register_routes()
    # the loopback interface, where the default security asks for nothing
    return TestClient(api.app, client=("127.0.0.1", 50000)), api


ROUTES = {
    "/stats/community": {},
    "/stats/activity": {"window": "90d"},
    "/stats/hours": {},
    "/stats/aircraft": {"limit": 3},
    "/stats/leaderboard": {"metric": "kd_ratio", "period": "all"},
    "/stats/pilot": {"ucid": UCID, "period": "all"},
    "/stats/carrier": {},
    "/stats/carrier/pilot": {"ucid": UCID},
    "/stats/squadrons": {},
    "/stats/squadron": {"squadron_id": 3},
}


@pytest.fixture
def pool() -> StubPool:
    return StubPool()


@pytest.fixture
def client(pool) -> TestClient:
    return make_api(pool)[0]


# --------------------------------------------------------------------------- the contract

@pytest.mark.parametrize("path", ROUTES)
def test_every_route_serves_the_real_read_over_all_servers(client, pool, path):
    """The real site_reads function runs, every statement is bound to every server, the model accepts it."""
    response = client.get(path, params=ROUTES[path], headers=HEADERS)

    assert response.status_code == 200, response.text
    assert pool.scoped_servers() == {tuple(sorted(DB_SERVERS))}


def test_the_community_figures_add_the_air_starts_to_the_takeoffs(client):
    body = client.get("/stats/community", headers=HEADERS).json()

    assert body["sorties"] == 5 + 2 and body["air_starts"] is True
    assert body["active_change"] == 1


def test_the_pilot_answer_carries_profile_standing_and_progress(client):
    body = client.get("/stats/pilot", params={"ucid": UCID}, headers=HEADERS).json()

    assert body["profile"]["found"] is True
    assert [entry["ucid"] for entry in body["profile"]["ucids"]] == [UCID, "11112222333344445555666677778888"]
    assert body["profile"]["rating"]["conservative"] == pytest.approx(25.0 - 3 * 8.3)
    assert body["profile"]["recent"][0]["hop_on"] == NOW.isoformat()
    assert body["standing"]["place"] == 3 and body["standing"]["period"] == "quarter"
    assert body["progress"]["period"] == "quarter" and body["progress"]["sorties"] == 0


def test_the_squadron_detail_carries_its_rank_roster_and_credits(client):
    body = client.get("/stats/squadron", params={"squadron_id": 3}, headers=HEADERS).json()

    assert (body["rank"], body["total"]) == (1, 1)
    assert body["roster"][0]["kd"] == 2.0 and body["roster"][0]["sorties"] == 6
    assert body["credits"] == [{"ucid": UCID, "name": "Player1", "points": 120}]


def test_the_leaderboard_hands_its_parameters_to_the_read(client):
    body = client.get("/stats/leaderboard", headers=HEADERS,
                      params={"metric": "ships", "period": "nonsense", "offset": 50, "sort": "kills",
                              "direction": "asc"}).json()

    assert (body["metric"], body["period"], body["sort"], body["direction"], body["offset"]) == \
        ("ships", "all", "kills", "asc", 50)
    assert body["rows"][0]["value"] == 7200


# --------------------------------------------------------------------------- auth

@pytest.mark.parametrize("path", ROUTES)
def test_a_route_refuses_a_request_without_the_key_even_on_loopback(client, path):
    response = client.get(path, params=ROUTES[path])

    assert response.status_code == 403
    assert response.json() == {"detail": "Invalid authentication"}


def test_a_wrong_key_is_refused(client):
    assert client.get("/stats/community", headers={"X-API-Key": "wrong"}).status_code == 403


def test_the_endpoint_own_security_rule_can_open_a_route(pool):
    """The minimum binds the network DEFAULT only: an endpoint rule written by the operator wins."""
    client, _ = make_api(pool, {"auth": {"api_key": KEY},
                                "endpoints": {"stats/community": {"security": {"local": "none"}}}})

    assert client.get("/stats/community").status_code == 200
    assert client.get("/stats/hours").status_code == 403


def test_a_disabled_endpoint_is_not_registered(pool):
    client, _ = make_api(pool, {"auth": {"api_key": KEY}, "endpoints": {"stats/carrier": {"enabled": False}}})

    assert client.get("/stats/carrier", headers=HEADERS).status_code == 404
    assert client.get("/stats/carrier/pilot", params={"ucid": UCID}, headers=HEADERS).status_code == 200


# --------------------------------------------------------------------------- the server scope

def test_server_name_narrows_every_statement_to_that_server(client, pool):
    assert client.get("/stats/community", params={"server_name": "VEAF Retired"},
                      headers=HEADERS).status_code == 200

    assert pool.scoped_servers() == {("VEAF Retired",)}


def test_an_instance_alias_resolves_to_its_server(client, pool):
    assert client.get("/stats/hours", params={"server_name": "training"}, headers=HEADERS).status_code == 200

    assert pool.scoped_servers() == {("VEAF Training",)}


def test_a_configured_server_without_any_mission_is_served_at_zero(client, pool):
    body = client.get("/stats/aircraft", params={"server_name": "VEAF New"}, headers=HEADERS)

    assert body.status_code == 200
    assert pool.scoped_servers() == {("VEAF New",)}


def test_an_unknown_server_is_a_404_and_reads_nothing(client, pool):
    response = client.get("/stats/community", params={"server_name": "Nope"}, headers=HEADERS)

    assert response.status_code == 404
    assert pool.scoped_servers() == set()


def test_a_database_without_any_mission_scopes_to_no_server():
    empty = StubPool(servers=())
    client, _ = make_api(empty)

    assert client.get("/stats/hours", headers=HEADERS).status_code == 200
    assert empty.scoped_servers() == {()}


def test_a_pilot_ucid_is_read_without_its_blanks(client, pool):
    assert client.get("/stats/carrier/pilot", params={"ucid": f" {UCID} "}, headers=HEADERS).status_code == 200

    bound = [params["ucids"] for _, params in pool.calls if isinstance(params, dict) and "ucids" in params]
    assert bound and all(ucids == [UCID] for ucids in bound)


# --------------------------------------------------------------------------- answers that are not a page

def _recorder(answer: Any):
    async def read(*_args, **_kwargs):
        return answer
    return read


def test_a_pilot_without_a_session_is_a_404(client, monkeypatch):
    monkeypatch.setattr(site_reads, "pilot_profile", _recorder({"found": False}))

    assert client.get("/stats/pilot", params={"ucid": UCID}, headers=HEADERS).status_code == 404


@pytest.mark.parametrize("path,read", [("/stats/carrier", "carrier_board"),
                                       ("/stats/carrier/pilot", "carrier_record"),
                                       ("/stats/squadron", "squadron_detail")])
def test_a_read_that_answers_none_is_a_404(client, monkeypatch, path, read):
    monkeypatch.setattr(site_reads, read, _recorder(None))

    assert client.get(path, params=ROUTES[path], headers=HEADERS).status_code == 404


def test_a_database_without_squadrons_answers_an_empty_list(client, monkeypatch):
    monkeypatch.setattr(site_reads, "squadrons", _recorder([]))

    assert client.get("/stats/squadrons", headers=HEADERS).json() == []


def test_a_missing_statistics_view_is_a_503(client, monkeypatch):
    async def missing(*_args, **_kwargs):
        raise UndefinedTable('relation "mv_site_hours" does not exist')
    monkeypatch.setattr(site_reads, "hours_of_day", missing)

    assert client.get("/stats/hours", headers=HEADERS).status_code == 503


@pytest.mark.parametrize("path,params", [("/stats/pilot", {}),
                                         ("/stats/carrier/pilot", {"ucid": ""}),
                                         ("/stats/carrier/pilot", {"ucid": "   "}),
                                         ("/stats/pilot", {"ucid": "   "}),
                                         ("/stats/aircraft", {"limit": 0}),
                                         ("/stats/aircraft", {"limit": 51}),
                                         ("/stats/leaderboard", {"offset": -1}),
                                         ("/stats/leaderboard", {"direction": "up"}),
                                         ("/stats/squadron", {"squadron_id": "x"})])
def test_a_malformed_parameter_is_a_422(client, path, params):
    assert client.get(path, params=params, headers=HEADERS).status_code == 422
