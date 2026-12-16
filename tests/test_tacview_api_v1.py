"""The ``/api/v1`` replay slice, driven through the real v1 surface.

Every test builds a FastAPI app and mounts it through ``api_v1.install`` — the one path the bot's own
mount takes, rows and the slice's one hand-written bytes route alike — and calls it through the ASGI
client with an api key. The actions are the shipped ``plugins.tacview.actions`` ones; the database is
a pool double that records every statement it is asked to run, so "no SQL was executed" is a count
and not an intention. The one download that really streams reads a REAL ACMI through a node double.

Pinned:

* the three rows: their paths, their action, their ``PERSONAL`` class, their empty ``min_auth`` and
  their ``mcp=False`` — the class supplies both policies, so no row states either;
* each row answers 200 with the envelope and the keys the site read carries, and the index binds the
  fleet scope the RECORDINGS name;
* an empty index page is a success with ``rows: []``; an unknown recording is 404 with ``code``;
* ``401`` anonymous, ``200`` with a key, on every row AND on the download route;
* an over-large ``limit`` is served the ceiling, proven from the recorded statement's own binds, and
  the pilot search enforces its own cap;
* the download serves the file's exact bytes as ``application/octet-stream``, and one flight's window
  as ``trim()`` writes it;
* a refused ``flight`` is 404 with the JSON envelope — proven, not asserted: the body is not bytes
  and the node was never asked for a window.
"""
from __future__ import annotations

import datetime
import os
import sys
import types
from typing import Any

import pytest
from fastapi import FastAPI

import core.actions as actions_module
import plugins.restapi.api_v1 as api_v1
from conftest import asgi_client
from core.action_surface import Risk, endpoint_rows, register_endpoint, reset_endpoints
from core.actions import ActionContext, discover_actions
from core.tacview import trim
from services.webservice.api_auth import ApiAuthPolicy, ApiVerifier
from test_core_tacview_acmi import write_acmi

#: the static key every test that needs one presents
API_KEY = "test-api-key"

#: loopback left open, which is what a plain READ keeps using — the PERSONAL class floor outranks it
OPEN_LOCAL = {"auth": {"api_key": API_KEY},
              "security": {"default": {"local": "none", "trusted": "api_key", "remote": "jwt"}}}

#: the one table a database carrying the replay index has
REPLAY_TABLES = frozenset({"tacview_recordings"})

#: the seeded recording the detail and the download answer, and a second one the index lists
RECORDING = {
    "id": 2, "node_name": "NODE-1", "server_name": "SER-1", "path": "2024-06/rec-2.acmi",
    "size": 4096, "duration": 120.0, "title": "Operation Urban Thunder",
    "reference_time": datetime.datetime(2026, 12, 1, 19, 0, 0),
    "recording_time": datetime.datetime(2026, 12, 1, 19, 0, 5),
    "data_source": "DCS", "data_recorder": "DCS", "aircraft": 1, "root": "",
}

#: the fixture ACMI's object 7: the pilot and the window its clip is cut from
FLIGHT_OBJECT_ID = 7
FLIGHT_PILOT = "Pilot07"
FLIGHT_CREATED = 30.0
FLIGHT_LEFT = 120.0

#: the one aircraft row the recording carries
AIRCRAFT = {"object_id": FLIGHT_OBJECT_ID, "type": "F-16C_50", "name": "F-16C_50",
            "pilot": FLIGHT_PILOT, "group_name": "Green", "created_offset": FLIGHT_CREATED,
            "deleted_offset": FLIGHT_LEFT}

#: the rows exactly, in the order the design record lists them
DECLARED = [
    ("GET", "/replays", "list_replay_recordings"),
    ("GET", "/replays/pilots", "find_replay_pilots"),
    ("GET", "/replays/{recording_id}", "get_replay_recording"),
]

#: path -> the keys each answer carries
EXPECTED = {
    "/api/v1/replays": {"rows", "total", "offset", "limit", "indexed"},
    "/api/v1/replays/pilots": {"query", "pilots", "limit"},
    "/api/v1/replays/2": {"recording", "aircraft"},
}

#: the one hand-written bytes path of this slice
DOWNLOAD_PATH = "/api/v1/replays/2/download"


# ------------------------------------------------------------------------------- test doubles

class CursorDouble:
    """A cursor that answers one statement from :meth:`PoolDouble.answer` and records it."""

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
        return await CursorDouble(self._pool.statements, self._pool.answer).execute(statement,
                                                                                    params)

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
        self.answer = answer or replay_answers()

    def connection(self) -> _ConnectionContext:
        return _ConnectionContext(self)

    def queries(self) -> list[str]:
        """The statements that ran, normalised, for an assertion that reads like one."""
        return [" ".join(statement.split()) for statement, _ in self.statements]


def recording_row(ident: int = 2) -> dict:
    """One seeded recording in the list read's own columns."""
    return dict(RECORDING, id=ident, title=f"Recording {ident}")


def replay_answers(tables: frozenset = REPLAY_TABLES) -> Any:
    """``answer(statement, params) -> rows`` for every statement these reads run."""

    def answer(statement: str, params: Any) -> list:
        sql = " ".join(statement.split())
        bound = params if isinstance(params, dict) else {}
        if "to_regclass" in sql:
            return [{"present": bound.get("name") in tables}]
        if "DISTINCT server_name FROM tacview_recordings" in sql:
            return [("SER-1",), ("SER-2",)] if "tacview_recordings" in tables else []
        if "ORDER BY a.created_offset, a.object_id" in sql:      # one recording's aircraft
            return [dict(AIRCRAFT)] if bound.get("recording_id") == 2 else []
        if "a.object_id = %(object_id)s" in sql:                # the flight lookup the trim uses
            if bound.get("recording_id") == 2 and bound.get("object_id") == FLIGHT_OBJECT_ID:
                return [{"object_id": FLIGHT_OBJECT_ID, "pilot": FLIGHT_PILOT,
                         "created_offset": FLIGHT_CREATED, "deleted_offset": FLIGHT_LEFT}]
            return []
        if "GROUP BY a.pilot" in sql:                            # the pilot search
            return [{"name": "PilotTwo", "hits": 4}, {"name": "Pilot07", "hits": 1}]
        if sql.startswith("SELECT COUNT(*) AS total"):
            return [{"total": 2}]
        if "ORDER BY" in sql and "LIMIT %(limit)s OFFSET %(offset)s" in sql:  # the list page
            return [recording_row(3), recording_row(2)]
        if "WHERE r.id = %(recording_id)s" in sql:               # the detail read
            return [dict(RECORDING, root=bound.get("root", RECORDING["root"]))] \
                if bound.get("recording_id") == 2 else []
        return []

    return answer


class FakeNode:
    """The node double: ``read_file_window`` reads a REAL file with the master's own seek."""

    def __init__(self):
        self.calls: list[tuple[str, int]] = []

    async def read_file_window(self, path, *, length, offset=None, behind=None):
        from pathlib import Path

        self.calls.append((str(path), int(offset or 0)))
        data = Path(path).read_bytes()
        size = len(data)
        assert behind is None, "the download reads forward, never from the tail"
        start = min(int(offset or 0), size)
        end = min(size, start + length)
        return data[start:end], size, float(size)


# ---------------------------------------------------------------------------------- the harness


@pytest.fixture
def rows():
    """The tacview plugin's rows through the REAL discovery path, with process state restored."""
    saved_registry = dict(actions_module.action_registry())
    saved_kinds = dict(actions_module._ACTION_KINDS)
    saved_rows = endpoint_rows()
    for name in ("plugins.tacview.actions", "plugins.tacview.api"):
        sys.modules.pop(name, None)
    actions_module._ACTIONS.clear()
    actions_module._ACTION_KINDS.clear()
    reset_endpoints()
    discover_actions(["tacview"])
    from core.action_surface import discover_endpoints

    discovered = discover_endpoints(["tacview"])
    try:
        yield discovered
    finally:
        reset_endpoints()
        if saved_rows:
            for row in saved_rows:
                register_endpoint(row)
        for name in ("plugins.tacview.actions", "plugins.tacview.api"):
            sys.modules.pop(name, None)
        actions_module._ACTIONS.clear()
        actions_module._ACTIONS.update(saved_registry)
        actions_module._ACTION_KINDS.clear()
        actions_module._ACTION_KINDS.update(saved_kinds)


def server(name: str) -> Any:
    """A server double: the name resolver reads ``name`` and the scope reads ``locals``."""
    return types.SimpleNamespace(name=name, display_name=name, locals={})


def plugin_for(pool: PoolDouble, *, config: dict | None = None, nodes: dict | None = None,
               servers: tuple = ()) -> Any:
    """A plugin double shaped where the v1 guard reads it: a node with a pool, and a bus."""
    return types.SimpleNamespace(
        node=types.SimpleNamespace(apool=pool, plugins=["tacview"], all_nodes=nodes or {}),
        bus=types.SimpleNamespace(servers={name: server(name) for name in servers}),
        locals={"DEFAULT": config or OPEN_LOCAL},
        get_config=lambda: config or OPEN_LOCAL,
    )


def mounted(rows, pool: PoolDouble, *, config: dict | None = None,
            nodes: dict | None = None, servers: tuple = ()) -> FastAPI:
    """An app carrying the rows and the plugin's own bytes route, mounted the way the bot mounts."""
    app = FastAPI()
    plugin = plugin_for(pool, config=config, nodes=nodes, servers=servers)
    verifier = ApiVerifier(ApiAuthPolicy.from_plugin_config(plugin.get_config()))
    api_v1.install(app, plugin=plugin, verifier=verifier, rows=rows)
    return app


def context_for(pool: PoolDouble) -> ActionContext:
    """A machine context (the v1 guard's own scope) for calling an action without the transport."""
    ctx = ActionContext(node=types.SimpleNamespace(apool=pool),
                        bus=types.SimpleNamespace(servers={}))
    ctx._transport = api_v1.TRANSPORT_PLUGIN
    ctx._scope = api_v1.MACHINE_SCOPE
    ctx._audit_user = "[api:key/test]"
    return ctx


def export_with_acmi(tmp_path) -> Any:
    """A real ACMI under an export root, and the root itself."""
    root = tmp_path / "export"
    (root / "2024-06").mkdir(parents=True)
    write_acmi(root / "2024-06" / "rec-2.acmi")
    return root


def download_answers(root: Any) -> Any:
    """The replay answers with the seeded recording's root pointing at a real export directory."""
    base = replay_answers()

    def answer(statement: str, params: Any) -> list:
        sql = " ".join(statement.split())
        bound = params if isinstance(params, dict) else {}
        if "WHERE r.id = %(recording_id)s" in sql:
            if bound.get("recording_id") != 2:
                return []
            return [dict(RECORDING, root=str(root))]
        return base(statement, params)

    return answer


# ------------------------------------------------------- 1. what the discovery yields, and its shape

def test_the_api_module_declares_exactly_the_rows(rows):
    assert [(row.method, row.path, row.action) for row in rows] == DECLARED
    assert {row.owner for row in rows} == {"tacview"}
    assert [row.risk for row in rows] == [Risk.PERSONAL] * len(rows), \
        "every payload carries the pilot names its recordings wrote"
    assert [row.min_auth for row in rows] == [""] * len(rows), \
        "the PERSONAL class supplies the api-key floor; the row states none"
    assert [row.mcp for row in rows] == [False] * len(rows), \
        "handing other players' names to an agent is not a decision anybody took"
    # the count is the registry's own, never a literal typed here
    live = [row for row in endpoint_rows() if row.owner == "tacview"]
    assert len(rows) == len(live) == len(DECLARED)


def test_the_download_is_a_declared_route_beside_the_rows(rows):
    """A bytes answer is not a row: it is declared, and kept out of the row registry."""
    from plugins.tacview import api as tacview_api

    assert tacview_api.DOWNLOAD_ROW.risk is Risk.PERSONAL
    assert tacview_api.DOWNLOAD_ROW not in rows
    assert tacview_api.DOWNLOAD_ROW.path not in {row.path for row in rows}
    assert callable(tacview_api.v1_routers)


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
    # the fleet scope comes from the RECORDINGS, not from the configured server list
    binds = [params.get("servers") for _, params in pool.statements if isinstance(params, dict)]
    assert ["SER-1", "SER-2"] in binds, f"the fleet scope never bound the recordings' servers: {binds}"
    index = answers["/api/v1/replays"].json()
    assert index["total"] == 2 and index["indexed"] is True
    assert [row["id"] for row in index["rows"]] == [3, 2]


@pytest.mark.asyncio
async def test_an_empty_index_page_is_a_state_not_an_absence(rows):
    """A filter that matches nothing answers 200 with ``rows: []``, never a 404."""

    def answer(statement: str, params: Any) -> list:
        sql = " ".join(statement.split())
        if "ORDER BY" in sql and "LIMIT %(limit)s OFFSET %(offset)s" in sql:
            return []
        if sql.startswith("SELECT COUNT(*) AS total"):
            return [{"total": 0}]
        return replay_answers()(statement, params)

    pool = PoolDouble(answer=answer)
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/replays", params={"pilot": "nobody"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["rows"] == [] and body["total"] == 0 and body["indexed"] is True
    assert "code" not in body


@pytest.mark.asyncio
async def test_an_installation_without_the_index_answers_an_unindexed_page(rows):
    """A database the tacview plugin never wrote to is 200 with ``indexed: false``, not an error."""
    pool = PoolDouble(answer=replay_answers(tables=frozenset()))
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        index = await client.get("/api/v1/replays", headers={"X-API-Key": API_KEY})
        detail = await client.get("/api/v1/replays/2", headers={"X-API-Key": API_KEY})

    assert index.status_code == 200, index.text
    assert index.json()["rows"] == [] and index.json()["indexed"] is False
    assert detail.status_code == 404, detail.text
    assert detail.json()["code"] == "not_found"


# ------------------------------------------------------------------ 3. no credential is a 401

@pytest.mark.asyncio
async def test_no_credential_is_401_on_every_row_and_the_download(rows):
    """The PERSONAL class floor outranks the READ class floor's anonymous loopback."""
    app = mounted(rows, PoolDouble())

    async with asgi_client(app) as client:
        answers = {path: await client.get(path) for path in (*EXPECTED, DOWNLOAD_PATH)}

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
        response = await client.get("/api/v1/replays", params={"server_name": "GHOST-1"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 404, response.text
    assert response.json() == {"status": "error", "message": "Server 'GHOST-1' not found.",
                               "code": "not_found"}
    assert pool.statements == [], f"a refused name still ran SQL: {pool.queries()}"


@pytest.mark.asyncio
async def test_a_named_server_narrows_the_index_to_that_one_server(rows):
    """``server_name`` resolves, the scope binds it, and the read's own server term names it."""
    pool = PoolDouble()
    app = mounted(rows, pool, servers=("SER-1", "SER-2"))

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/replays", params={"server_name": "SER-2"},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    binds = [params for _, params in pool.statements
             if isinstance(params, dict) and "servers" in params]
    assert binds, f"the index never ran: {pool.queries()}"
    assert all(b["servers"] == ["SER-2"] for b in binds), binds
    assert all(b.get("server") == "SER-2" for b in binds), binds
    assert not any("DISTINCT server_name FROM tacview_recordings" in sql
                   for sql in pool.queries()), "a scoped read still walked the fleet"


# ------------------------------------------------------- 5. the {recording_id} path segment

@pytest.mark.asyncio
async def test_an_unknown_or_non_numeric_recording_id_is_404_with_code(rows):
    app = mounted(rows, PoolDouble())

    async with asgi_client(app) as client:
        ghost = await client.get("/api/v1/replays/99", headers={"X-API-Key": API_KEY})
        words = await client.get("/api/v1/replays/urban-thunder",
                                 headers={"X-API-Key": API_KEY})

    for response, name in ((ghost, 99), (words, "urban-thunder")):
        assert response.status_code == 404, response.text
        body = response.json()
        assert body["status"] == "error"
        assert body["code"] == "not_found"
        assert body["message"] == f"No recording with id {name}."


# ------------------------------------------- 6. the page bounds, proven from the recorded binds

@pytest.mark.asyncio
async def test_an_oversized_limit_is_clamped_in_the_statement_that_runs(rows):
    pool = PoolDouble()
    app = mounted(rows, pool)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/replays", params={"limit": 5000, "offset": -9},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["limit"] == 200 and body["offset"] == 0
    ran = [(sql, params) for sql, params in pool.statements
           if "LIMIT %(limit)s OFFSET %(offset)s" in " ".join(sql.split())]
    assert ran, f"the index never ran: {pool.queries()}"
    assert ran[-1][1]["limit"] == 200, "the statement was asked for more than the ceiling"
    assert ran[-1][1]["offset"] == 0, "a negative page start was bound"


@pytest.mark.asyncio
async def test_the_pilot_search_needs_two_characters_and_enforces_its_own_cap(rows):
    short_pool = PoolDouble()
    app = mounted(rows, short_pool)

    async with asgi_client(app) as client:
        short = await client.get("/api/v1/replays/pilots", params={"query": "P"},
                                 headers={"X-API-Key": API_KEY})

    assert short.status_code == 200, short.text
    assert short.json()["pilots"] == [] and short.json()["limit"] == 25
    assert short_pool.statements == [], f"a one-letter query still ran SQL: {short_pool.queries()}"

    pool = PoolDouble()
    app = mounted(rows, pool)
    async with asgi_client(app) as client:
        wide = await client.get("/api/v1/replays/pilots", params={"query": "Pilot", "limit": 500},
                                headers={"X-API-Key": API_KEY})

    assert wide.status_code == 200, wide.text
    assert wide.json()["limit"] == 50, "the search bounds its page at 50 whatever the caller asks"
    assert [row["name"] for row in wide.json()["pilots"]] == ["PilotTwo", "Pilot07"]
    ran = [(sql, params) for sql, params in pool.statements if "GROUP BY a.pilot" in sql]
    assert ran and ran[-1][1]["limit"] == 50, ran


@pytest.mark.asyncio
async def test_a_malformed_day_is_a_400_naming_the_parameter(rows):
    broken_pool = PoolDouble()
    app = mounted(rows, broken_pool)

    async with asgi_client(app) as client:
        broken = await client.get("/api/v1/replays", params={"date_from": "not-a-date"},
                                  headers={"X-API-Key": API_KEY})

    assert broken.status_code == 400, broken.text
    assert broken.json()["status"] == "error"
    assert broken.json()["message"] == ("'date_from' must be an ISO date (YYYY-MM-DD), "
                                        "such as 2026-12-01.")
    assert broken_pool.statements == [], f"a refused day still ran SQL: {broken_pool.queries()}"

    pool = PoolDouble()
    app = mounted(rows, pool)
    async with asgi_client(app) as client:
        ran = await client.get("/api/v1/replays", params={"date_from": "2026-12-01",
                                                           "date_to": "2026-12-02"},
                               headers={"X-API-Key": API_KEY})

    assert ran.status_code == 200, ran.text
    binds = [params for _, params in pool.statements
             if isinstance(params, dict) and "since" in params]
    assert binds, f"the day filter never reached the statement: {pool.queries()}"
    assert binds[-1]["since"] == datetime.date(2026, 12, 1)
    assert binds[-1]["until"] == datetime.datetime(2026, 12, 3, 0, 0)


# ---------------------------------------------- 7. the hand-written bytes route, and its refusals

@pytest.mark.asyncio
async def test_the_download_serves_the_files_exact_bytes(rows, tmp_path):
    root = export_with_acmi(tmp_path)
    pool = PoolDouble(answer=download_answers(root))
    app = mounted(rows, pool, nodes={"NODE-1": FakeNode()})

    async with asgi_client(app) as client:
        response = await client.get(DOWNLOAD_PATH, headers={"X-API-Key": API_KEY})

    expected = (root / "2024-06" / "rec-2.acmi").read_bytes()
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == 'attachment; filename="rec-2.acmi"'
    assert response.content == expected, "the route did not hand over the stored file"


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ['rec"x.acmi', "rec\nx.acmi", "Übung-1.acmi"],
                         ids=["quote", "newline", "non-ascii"])
async def test_a_hostile_stored_name_still_answers_a_legal_header(rows, tmp_path, stored):
    """A recording name from the index is untrusted: the header stays legal and readable."""
    if os.name == "nt" and any(ch in '<>:"/\\|?*' or ord(ch) < 32 for ch in stored):
        pytest.skip("a file name with this character cannot exist on Windows; "
                    "test_http_names.py pins the header builder for it directly")
    root = tmp_path / "export"
    (root / "2024-06").mkdir(parents=True)
    write_acmi(root / "2024-06" / stored)
    base = replay_answers()

    def answer(statement: str, params: Any) -> list:
        sql = " ".join(statement.split())
        if "WHERE r.id = %(recording_id)s" in sql:
            return [dict(RECORDING, root=str(root), path=f"2024-06/{stored}")]
        return base(statement, params)

    app = mounted(rows, PoolDouble(answer=answer), nodes={"NODE-1": FakeNode()})

    async with asgi_client(app) as client:
        response = await client.get(DOWNLOAD_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    header = response.headers["content-disposition"]
    assert "\r" not in header and "\n" not in header, repr(header)
    assert header.count('"') == 2, f"a bare quote reached the header: {header!r}"
    assert "filename*=UTF-8''" in header, header


@pytest.mark.asyncio
async def test_a_flight_download_is_that_aircrafts_trimmed_window(rows, tmp_path):
    root = export_with_acmi(tmp_path)
    pool = PoolDouble(answer=download_answers(root))
    app = mounted(rows, pool, nodes={"NODE-1": FakeNode()})
    acmi = root / "2024-06" / "rec-2.acmi"

    async with asgi_client(app) as client:
        response = await client.get(DOWNLOAD_PATH, params={"flight": FLIGHT_OBJECT_ID},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == \
        f'attachment; filename="rec-2-{FLIGHT_PILOT}.acmi"'
    expected = tmp_path / "expected.acmi"
    from core.tacview.transfer import FLIGHT_MARGIN

    trim(acmi, expected, FLIGHT_CREATED - FLIGHT_MARGIN, FLIGHT_LEFT + FLIGHT_MARGIN)
    assert response.content == expected.read_bytes(), "the streamed clip is not trim()'s window"


@pytest.mark.asyncio
async def test_a_refused_flight_is_404_and_the_body_is_the_envelope_not_bytes(rows, tmp_path):
    """An aircraft the recording does not hold: 404 with the JSON envelope, and no file read."""
    root = export_with_acmi(tmp_path)
    node = FakeNode()
    pool = PoolDouble(answer=download_answers(root))
    app = mounted(rows, pool, nodes={"NODE-1": node})

    async with asgi_client(app) as client:
        response = await client.get(DOWNLOAD_PATH, params={"flight": 99},
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 404, response.text
    assert response.headers["content-type"].startswith("application/json"), response.headers
    body = response.json()
    assert body["status"] == "error"
    assert body["code"] == "not_found"
    assert body["message"] == "Recording 2 carries no aircraft 99."
    assert node.calls == [], f"a refused flight still read the file: {node.calls}"


@pytest.mark.asyncio
async def test_an_unknown_recording_download_is_404_with_code(rows, tmp_path):
    root = export_with_acmi(tmp_path)
    node = FakeNode()
    pool = PoolDouble(answer=download_answers(root))
    app = mounted(rows, pool, nodes={"NODE-1": node})

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/replays/99/download",
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 404, response.text
    assert response.json()["code"] == "not_found"
    assert node.calls == []


@pytest.mark.asyncio
async def test_a_recording_whose_node_is_unreachable_is_404_not_an_exception(rows, tmp_path):
    """The row survives its node: no holder to read means the not-found answer, not a 500."""
    root = export_with_acmi(tmp_path)
    pool = PoolDouble(answer=download_answers(root))
    app = mounted(rows, pool, nodes={})

    async with asgi_client(app) as client:
        response = await client.get(DOWNLOAD_PATH, headers={"X-API-Key": API_KEY})

    assert response.status_code == 404, response.text
    body = response.json()
    assert body["code"] == "not_found"
    assert body["message"] == "The node holding the recording cannot be reached."


# ------------------------------------------- 8. the action called off the transport, in kind

@pytest.mark.asyncio
async def test_the_index_action_refuses_an_unknown_server_itself(rows):
    """Calling the action without the transport answers the same sentence and runs no statement."""
    from plugins.tacview import actions as tacview_actions

    pool = PoolDouble()
    result = await tacview_actions.list_replay_recordings(context_for(pool),
                                                          server_name="GHOST-1")

    assert result.success is False
    assert result.code == "not_found"
    assert result.message == "Server 'GHOST-1' not found."
    assert pool.statements == [], f"a refused name still ran SQL: {pool.queries()}"
