"""The public site's replay library: the list, its filters, one recording, and its file.

WHAT THIS SUITE PINS
--------------------
* the page is an OPTIONAL nav entry: a site whose ``nav`` list does not name ``replays`` offers no
  menu entry, answers the not-found page and runs no read at all;
* an index that holds no recording renders ONE sentence — the empty state, not an error — and an
  index whose table is absent from this database renders the same state;
* the pilot term is a contains match on an AIRCRAFT's pilot, so a recording is found by a name only
  one of its aircraft carries;
* one recording's page lists its aircraft in CREATION order (``created_offset``), whatever order the
  rows came back in;
* a recording of another site's servers is never on the list, and its detail page answers 404;
* page 2 continues where page 1 stopped — no row of page 1 appears on page 2;
* the file route answers the recording's BYTES with ``Content-Disposition: attachment``, read in
  bounded windows, and refuses a stored path that climbs out of the recorded root;
* "my tacviews" exists only for a signed-in viewer whose UCIDs the `players`/`players_hist` tables
  answer names for: with those tables absent (no mission plugin) the page renders and the control is
  simply not drawn; with them, the switch narrows the list to the aircraft rows of the viewer's
  UCIDs, and to the names they flew under only for the rows that carry no UCID at all.

NOTHING HERE RAN AGAINST A REAL DATABASE. The pool is a stub that answers the read layer's own
statements with the same rules (site scope, contains match, newest first, paging), and the node is a
double that reads a REAL file with the master's own ``seek`` arithmetic.
"""
from __future__ import annotations

import html
import logging
import os
import re
import types
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from conftest import asgi_client, create_app, install_shell
from core.tacview import scan, trim
from core.utils.helper import ThreadSafeDict
from services.webservice import mount, site_pages, site_reads
from services.webservice.auth import discord_oauth, local as local_auth
from services.webservice.auth import routes as auth_routes
from services.webservice.pages import site_replays
from test_core_tacview_acmi import write_acmi

PASSWORD = "correct horse battery staple"
SESSION_SECRET = "r" * 40
COOKIE_NAME = "dcssb_test_session"

SERVERS_YAML = """\
Root-1:
  port: 10308
Root-2:
  port: 10309
Group-1:
  managed_by:
    - 5th Guards
"""

#: the Discord id the signing-in viewer is linked to; another pilot's is a different number.
DISCORD_ID = 987654321098765432
OTHER_DISCORD_ID = 1234509876

NOW = datetime(2024, 6, 30, 20, 0, 0)


def _aircraft(pilot: str, *, created: float = 0.0, deleted: float = 900.0,
              type_: str = "FA-18C_hornet", name: str = "Hornet", group: str = "") -> dict:
    """One ``tacview_aircraft`` row."""
    return {"object_id": int(created) + 1, "type": type_, "name": name, "pilot": pilot,
            "group_name": group, "created_offset": created, "deleted_offset": deleted}


def _recorded(row: dict) -> datetime:
    """The moment the double's row was made: its wall clock, or its own time zero when it has none."""
    return row.get("recording_time") or row["reference_time"]


def _rec(ident: int, *, server: str = "Root-1", days_ago: int = 0, title: str | None = None,
         aircraft: list[dict] | None = None, reference_days_ago: int | None = None) -> dict:
    """One ``tacview_recordings`` row, recorded *days_ago* UTC days back.

    *reference_days_ago* places the ACMI's own time zero somewhere else — a mission that ships its
    own date does exactly that, and then the two are years apart.
    """
    stamp = NOW - timedelta(days=days_ago)
    reference = NOW - timedelta(days=days_ago if reference_days_ago is None else reference_days_ago)
    return {"id": ident, "node_name": "NODE-1", "server_name": server,
            "root": "/srv/dcs/tacview", "path": f"2024-06/rec-{ident}.acmi",
            "size": 1024 * 1024 * 3, "mtime": 1.0, "duration": 3725.0,
            "title": title or f"Recording {ident}", "reference_time": reference,
            "recording_time": stamp, "data_source": "Tacview", "data_recorder": "DCSServerBot",
            "aircraft": list(aircraft if aircraft is not None else [_aircraft("Viper")])}


#: ``2`` carries a pilot no other recording carries, and its aircraft arrive OUT of creation order
#: so the page's own ordering is what puts them right.
RECORDINGS: list[dict] = [
    _rec(1, days_ago=2, title="Saturday night", aircraft=[_aircraft("Viper", created=0)]),
    _rec(2, days_ago=1, title="Sunday pair", aircraft=[_aircraft("Jester", created=300),
                                                       _aircraft("Viper", created=60)]),
    _rec(3, server="Group-1", days_ago=1, title="Another community",
         aircraft=[_aircraft("Elsewhere")]),
]
RECORDINGS += [_rec(100 + index, days_ago=10 + index, title=f"Filler {index}",
                    aircraft=[_aircraft(f"Filler-{index}")]) for index in range(28)]

#: UCID -> the Discord id it is linked to.
LINKS = {"u-root-1": DISCORD_ID, "u-other": OTHER_DISCORD_ID}
#: UCID -> every name that UCID flew under (``players`` UNION ``players_hist``).
NAMES = {"u-root-1": ["viper", "viper-1"], "u-other": ["someone-else"]}


# --------------------------------------------------------------------------- doubles

class _Cursor:
    def __init__(self, pool):
        self._pool = pool
        self._rows = iter(())

    async def execute(self, statement, params=None):
        self._pool.calls.append((statement, params))
        self._rows = iter(self._pool.answer(statement, params or {}))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._rows)
        except StopIteration:
            raise StopAsyncIteration from None


class _Connection:
    def __init__(self, pool):
        self._pool = pool

    def cursor(self, **_kwargs):
        return _Cursor(self._pool)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class StubPool:
    """A pool that answers the replay reads for the servers the request is scoped to."""

    def __init__(self, recordings=None, tables=None, checkpoints=None):
        self.calls: list[tuple[str, dict]] = []
        self.recordings: list[dict] = list(RECORDINGS if recordings is None else recordings)
        self.tables: set[str] = set({"tacview_recordings", "players", "players_hist"}
                                    if tables is None else tables)
        #: recording id -> the checkpoint rows it carries; empty is "nothing indexed here yet"
        self.checkpoints: set[int] = set(checkpoints or ())

    def connection(self):
        return _Connection(self)

    def _scoped(self, params) -> list[dict]:
        """The site's rows: its own servers' recordings AND the unattributed ones — a shared export
        directory names no server, and ``REPLAY_SCOPE`` admits those (``server_name IS NULL``)."""
        names = set((params or {}).get("servers") or ())
        return [row for row in self.recordings
                if row["server_name"] in names or row["server_name"] is None]

    def _filtered(self, params) -> list[dict]:
        """The site's rows after every filter the request states, newest first.

        Shared by the LIST statement and the COUNT statement: the page's rows and its total must
        answer the same set, which is exactly what a single statement with ``COUNT(*) OVER ()`` used
        to guarantee — and what this pair has to keep.
        """
        rows = self._scoped(params)
        if params.get("server"):
            rows = [row for row in rows if row["server_name"] == params["server"]]
        if params.get("since") is not None:
            # ``since`` arrives as a day, ``until`` as the following midnight: the statement
            # compares a timestamp column, so its double compares the day of the timestamp
            rows = [row for row in rows if _recorded(row).date() >= params["since"]]
        if params.get("until") is not None:
            rows = [row for row in rows if _recorded(row) < params["until"]]
        if params.get("pilot"):
            wanted = params["pilot"].lower()
            rows = [row for row in rows
                    if any(wanted in track["pilot"].lower() for track in row["aircraft"])]
        if params.get("pilots") or params.get("ucids"):
            names = set(params.get("pilots") or ())
            own = set(params.get("ucids") or ())

            def carries(track: dict) -> bool:
                # the UCID wins; the name only stands in for a row that carries none
                if own and track.get("player_ucid") in own:
                    return True
                return bool(names) and track.get("player_ucid") is None \
                    and track["pilot"].lower() in names

            rows = [row for row in rows
                    if any(carries(track) for track in row["aircraft"])]
        rows.sort(key=lambda row: (_recorded(row), row["id"]), reverse=True)
        return rows

    def answer(self, statement, params):
        if "to_regclass" in statement:
            return [{"present": params.get("name") in self.tables}]
        if "COUNT(*) AS total" in statement:
            return [{"total": len(self._filtered(params))}]
        if "FROM tacview_recordings r" in statement and "ORDER BY" in statement:
            rows = self._filtered(params)
            offset = int(params.get("offset") or 0)
            limit = int(params.get("limit") or 0)
            return [{**_columns(row, statement), "aircraft": len(row["aircraft"])}
                    for row in rows[offset:offset + limit]]
        if "ORDER BY a.created_offset" in statement:
            picked = [row for row in self.recordings if row["id"] == params.get("recording_id")]
            if not picked:
                return []
            tracks = sorted(picked[0]["aircraft"],
                            key=lambda track: (track["created_offset"], track["object_id"]))
            return [dict(track) for track in tracks]
        if "GROUP BY a.pilot" in statement:
            wanted = str(params.get("q") or "").lower()
            counted: dict[str, int] = {}
            for row in self._scoped(params):
                for track in row["aircraft"]:
                    name = track.get("pilot") or ""
                    if name and wanted in name.lower():
                        counted[name] = counted.get(name, 0) + 1
            ordered = sorted(counted.items(), key=lambda item: (-item[1], item[0].lower()))
            limit = int(params.get("limit") or 0)
            return [{"name": name, "hits": hits} for name, hits in ordered[:limit]]
        if "JOIN tacview_recordings" in statement:
            picked = [row for row in self._scoped(params)
                      if row["id"] == params.get("recording_id")]
            if not picked:
                return []
            return [dict(track) for track in picked[0]["aircraft"]
                    if track["object_id"] == params.get("object_id")]
        if "r.id = %(recording_id)s" in statement:
            picked = [row for row in self._scoped(params)
                      if row["id"] == params.get("recording_id")]
            # the checkpoint columns are the detail read's own; a table that does not exist answers
            # both FALSE on the read's side, so the double never hands over a column it cannot answer
            indexed = "tacview_checkpoints" in self.tables
            rows: list[dict] = []
            for row in picked:
                entry = {**_columns(row, statement), "aircraft": len(row["aircraft"])}
                if "AS has_checkpoint" in statement:
                    entry["has_checkpoint"] = bool(indexed and row["id"] in self.checkpoints)
                if "AS checkpoints_indexed" in statement:
                    entry["checkpoints_indexed"] = bool(indexed and self.checkpoints)
                rows.append(entry)
            return rows
        if "WHERE p.discord_id = %(discord_id)s" in statement:
            return [{"ucid": ucid, "name": "Pilot"} for ucid, link in LINKS.items()
                    if link == params.get("discord_id")]
        if "FROM players WHERE ucid" in statement:
            wanted = set(params.get("ucids") or ())
            names = {name for ucid in wanted for name in NAMES.get(ucid, ())}
            return [{"name": name} for name in sorted(names)]
        return []


#: Every column of a recording row the page code may read. A double that hands one over that the
#: statement does not select is worse than no double: it hides a missing column until production.
RECORDING_COLUMNS = ("id", "node_name", "server_name", "root", "path", "size", "duration", "title",
                     "reference_time", "recording_time", "data_source", "data_recorder")


def _columns(row: dict, statement: str) -> dict:
    """The columns the statement really selects, minus ``aircraft`` and ``total``.

    The statement is rendered WITH its column list, so a column the read forgot to select simply
    does not exist here either — which is how the download route's missing ``r.root`` was found.
    """
    return {key: row.get(key) for key in RECORDING_COLUMNS
            if re.search(rf"\br\.{key}\b", statement)}


class StubBus:
    def __init__(self, pool=None):
        self.apool = pool or StubPool()
        self.servers = ThreadSafeDict({server.name: server for server in default_servers()})
        #: the cluster's node registry — ``site_pages.node`` reads it through this object
        self.node = types.SimpleNamespace(name="NODE-1", all_nodes={})


def _server(name, managed_by=None):
    locals_ = {} if managed_by is None else {"managed_by": [managed_by]}
    return types.SimpleNamespace(name=name, locals=locals_, status=None, players={})


def default_servers():
    return (_server("Root-1"), _server("Root-2"), _server("Group-1", "5th Guards"))


class FakeNode:
    """The node double: ``read_file_window`` reads a REAL file with the master's own seek."""

    def __init__(self):
        self.calls: list[tuple[str, int]] = []

    async def read_file_window(self, path, *, length, offset=None, behind=None):
        self.calls.append((str(path), int(offset or 0)))
        data = Path(path).read_bytes()
        size = len(data)
        assert behind is None, "the download reads forward, never from the tail"
        start = min(int(offset or 0), size)
        end = min(size, start + length)
        return data[start:end], size, float(size)


@pytest.fixture
def bus():
    from core.services.registry import ServiceRegistry
    from services.servicebus import ServiceBus

    previous = ServiceRegistry._singletons.get(ServiceBus)
    stub = StubBus()
    ServiceRegistry._singletons[ServiceBus] = stub
    # the site reads the WEBSERVICE's pool, so this test serves it from the stub bus's own
    from services.webservice import db_pool
    previous_pool = db_pool._pool
    db_pool._pool = types.SimpleNamespace(connection=lambda: stub.apool.connection())
    try:
        yield stub
    finally:
        db_pool._pool = previous_pool
        if previous is None:
            ServiceRegistry._singletons.pop(ServiceBus, None)
        else:
            ServiceRegistry._singletons[ServiceBus] = previous


@pytest.fixture(autouse=True)
def restore_console_mount():
    saved = mount._PREFIX
    try:
        yield
    finally:
        mount._PREFIX = saved


@pytest.fixture
def config_dir(tmp_path):
    (tmp_path / "servers.yaml").write_text(SERVERS_YAML, encoding="utf-8")
    return tmp_path


#: the menu a site serves with the Replay library ON — the shipped default plus the optional entry.
NAV_ON: tuple[str, ...] = ("overview", "players", "replays")
#: the same menu with the entry left out: the shipped default, i.e. the page is OFF.
NAV_OFF: tuple[str, ...] = ("overview", "players")


def site_config(**overrides):
    root = {"slug": "", "branding": {"title": "Root Site"}, "nav": list(NAV_ON)}
    root.update(overrides.get("root") or {})
    group = {"slug": "group1", "group_role": "5th Guards", "branding": {"title": "5th Guards"},
             "nav": list(NAV_ON)}
    group.update(overrides.get("group1") or {})
    return {"sites": {"root": root, "group1": group}}


def door_config(users=None) -> dict:
    config = site_config()
    config.update({
        "session": {"secret": SESSION_SECRET, "cookie_name": COOKIE_NAME, "max_age": 600},
        "auth": {"public_base_url": "http://localhost:9876",
                 "local": {"enabled": True, "users": users or [
                     {"username": str(DISCORD_ID), "roles": [],
                      "password_hash": local_auth.hash_password(
                          PASSWORD, iterations=local_auth.MIN_ITERATIONS)}]}},
    })
    return config


def build(config_dir, config=None):
    app = create_app()
    registrar = install_shell(app, node=types.SimpleNamespace(master=True,
                                                             config_dir=str(config_dir)),
                              config=config or site_config())
    return app, registrar


async def _login(client, username: str | None = None) -> None:
    page = await client.get(auth_routes.LOGIN_PATH)
    token = re.search(r'name="_csrf_token" value="([^"]*)"', page.text).group(1)
    response = await client.post(auth_routes.LOGIN_PATH,
                                 data={"username": username or str(DISCORD_ID),
                                       "password": PASSWORD, "_csrf_token": token})
    assert response.status_code == 303, "the pin could not sign in"


def _body(text: str) -> str:
    """The document without the top bar, so a nav label cannot be read as a row or a control."""
    return text.split("</header>", 1)[-1]


def _row_hrefs(text: str) -> list[str]:
    """The recording addresses the table links, in the page's own order."""
    body = _body(text).split('class="tbl"', 1)[-1].split("</table>", 1)[0]
    return [html.unescape(href) for href in re.findall(r'<a class="nm" href="([^"]*)"', body)]


async def _page(app, path):
    """One GET against the real application, in-process."""
    async with asgi_client(app) as client:
        return await client.get(path)


# --------------------------------------------------------------------------- the switch

@pytest.mark.asyncio
async def test_the_page_off_is_not_offered_and_runs_no_read(bus, config_dir):
    """An optional page: no nav entry, the not-found document, and not one statement."""
    app, _ = build(config_dir, site_config(root={"nav": list(NAV_OFF)}))
    async with asgi_client(app) as http:
        home = await http.get("/")
        before = len(bus.apool.calls)
        page = await http.get(site_pages.REPLAYS_PATH)
        detail = await http.get(f"{site_pages.REPLAYS_PATH}/1")
        download = await http.get(f"{site_pages.REPLAYS_PATH}/1/download")
    assert site_pages.REPLAYS_PATH not in home.text, "the menu offers a page that is switched off"
    assert page.status_code == 404
    assert site_replays.EMPTY in page.text
    assert detail.status_code == 404 and download.status_code == 404
    assert len(bus.apool.calls) == before, "a switched-off page ran a read"


@pytest.mark.asyncio
async def test_a_site_naming_no_menu_keeps_the_page_off(bus, config_dir):
    config = site_config()
    config["sites"]["root"].pop("nav")
    app, _ = build(config_dir, config)
    async with asgi_client(app) as http:
        home = await http.get("/")
        page = await http.get(site_pages.REPLAYS_PATH)
    assert site_pages.REPLAYS_PATH not in home.text
    assert page.status_code == 404


@pytest.mark.asyncio
async def test_the_served_list_is_on_the_menu(bus, config_dir):
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        home = await http.get("/")
    assert site_pages.REPLAYS_PATH in home.text
    # the library is named for Tacview: DCS has its own track replays, and the two must not read
    # as the same thing in the menu
    assert "Tacview" in home.text
    assert "Replays" not in home.text


# --------------------------------------------------------------------------- the empty states

@pytest.mark.asyncio
async def test_an_empty_index_renders_the_empty_state(bus, config_dir):
    """No recording at all is a sentence, never an error and never an empty table."""
    bus.apool.recordings = []
    app, _ = build(config_dir)
    page = await _page(app, site_pages.REPLAYS_PATH)
    assert page.status_code == 200
    assert site_replays.EMPTY in page.text
    assert 'class="tbl"' not in page.text


@pytest.mark.asyncio
async def test_a_database_without_the_index_renders_the_same_state(bus, config_dir):
    """The tacview plugin's tables are its own: without them the page still answers."""
    bus.apool.tables = {"players", "players_hist"}
    app, _ = build(config_dir)
    page = await _page(app, site_pages.REPLAYS_PATH)
    assert page.status_code == 200
    assert site_replays.EMPTY in page.text


@pytest.mark.asyncio
async def test_a_filter_that_matches_nothing_has_its_own_sentence(bus, config_dir):
    app, _ = build(config_dir)
    page = await _page(app, f"{site_pages.REPLAYS_PATH}?q=nobody-at-all")
    assert page.status_code == 200
    assert site_replays.NO_MATCH in page.text
    assert 'class="tbl"' not in page.text


# --------------------------------------------------------------------------- the list

@pytest.mark.asyncio
async def test_the_list_is_newest_first_and_scoped_to_the_site(bus, config_dir):
    """A recording of another community's server is never on this site's list."""
    app, _ = build(config_dir)
    page = await _page(app, site_pages.REPLAYS_PATH)
    hrefs = _row_hrefs(page.text)
    assert hrefs[0].endswith("/replays/2") and hrefs[1].endswith("/replays/1")
    assert not any(href.endswith("/replays/3") for href in hrefs)
    assert "Another community" not in page.text


def _serve_pool(monkeypatch, stub):
    """Point the webservice pool at *stub*'s own, which is the pool the site reads."""
    from services.webservice import db_pool

    monkeypatch.setattr(db_pool, "_pool",
                        types.SimpleNamespace(connection=lambda: stub.apool.connection()))


@pytest.mark.asyncio
async def test_the_list_prints_and_sorts_by_the_moment_the_recording_was_made(monkeypatch,
                                                                             config_dir):
    """A mission that ships its own date puts its ReferenceTime in that date, so a list ordered by it
    buries yesterday's sortie under a 2021 heading. The wall clock the file was written wins."""
    from core.services.registry import ServiceRegistry
    from services.servicebus import ServiceBus

    recordings = [_rec(1, days_ago=1, reference_days_ago=1200, title="Yesterday, mission dated 2021"),
                  _rec(2, days_ago=30, title="A month ago")]
    stub = StubBus(StubPool(recordings=recordings))
    monkeypatch.setitem(ServiceRegistry._singletons, ServiceBus, stub)
    _serve_pool(monkeypatch, stub)
    app, _ = build(config_dir)
    page = await _page(app, site_pages.REPLAYS_PATH)
    assert [href.rsplit("/", 1)[-1] for href in _row_hrefs(page.text)] == ["1", "2"]
    assert (NOW - timedelta(days=1)).strftime("%Y-%m-%d") in page.text
    assert (NOW - timedelta(days=1200)).strftime("%Y-%m-%d") not in page.text


@pytest.mark.asyncio
async def test_the_day_filter_narrows_on_the_day_the_page_prints(monkeypatch, config_dir):
    """Both sides read the same moment: a day the list shows must not answer nothing, and a day it
    does not show must not admit a row."""
    from core.services.registry import ServiceRegistry
    from services.servicebus import ServiceBus

    recordings = [_rec(1, days_ago=1, reference_days_ago=1200, title="Yesterday, mission dated 2021"),
                  _rec(2, days_ago=30, title="A month ago")]
    stub = StubBus(StubPool(recordings=recordings))
    monkeypatch.setitem(ServiceRegistry._singletons, ServiceBus, stub)
    _serve_pool(monkeypatch, stub)
    app, _ = build(config_dir)
    shown = (NOW - timedelta(days=1)).strftime("%Y-%m-%d")
    page = await _page(app, f"{site_pages.REPLAYS_PATH}?from={shown}&to={shown}")
    assert [href.rsplit("/", 1)[-1] for href in _row_hrefs(page.text)] == ["1"]
    buried = (NOW - timedelta(days=1200)).strftime("%Y-%m-%d")
    page = await _page(app, f"{site_pages.REPLAYS_PATH}?from={buried}&to={buried}")
    assert _row_hrefs(page.text) == []


@pytest.mark.asyncio
async def test_the_pilot_filter_finds_a_recording_by_one_aircrafts_name(bus, config_dir):
    """The contains match runs on the AIRCRAFT rows: only recording 2 carries ``Jester``."""
    app, _ = build(config_dir)
    page = await _page(app, f"{site_pages.REPLAYS_PATH}?q=jester")
    assert page.status_code == 200
    assert [href.rsplit("/", 1)[-1] for href in _row_hrefs(page.text)] == ["2"]


@pytest.mark.asyncio
async def test_page_two_does_not_repeat_page_one(bus, config_dir):
    """The window continues where the previous page stopped, over the same order."""
    app, _ = build(config_dir)
    first = _row_hrefs((await _page(app, site_pages.REPLAYS_PATH)).text)
    second = _row_hrefs((await _page(app, f"{site_pages.REPLAYS_PATH}?page=2")).text)
    assert len(first) == 25
    assert second and not set(first) & set(second)
    expected = [row["id"] for row in sorted(
        (row for row in RECORDINGS if row["server_name"] in {"Root-1", "Root-2"}),
        key=lambda row: (row["reference_time"], row["id"]), reverse=True)]
    numbers = [int(href.rsplit("/", 1)[-1]) for href in first + second]
    assert numbers == expected, "the two pages are not one newest-first order"


@pytest.mark.asyncio
async def test_the_server_control_narrows_and_keeps_the_filter(bus, config_dir):
    app, _ = build(config_dir)
    page = await _page(app, f"{site_pages.REPLAYS_PATH}?server=Root-2")
    assert page.status_code == 200
    assert site_replays.NO_MATCH in page.text, "Root-2 holds no recording in this stub"


# --------------------------------------------------------------------------- one recording

@pytest.mark.asyncio
async def test_a_recordings_page_lists_its_aircraft_in_creation_order(bus, config_dir):
    app, _ = build(config_dir)
    page = await _page(app, f"{site_pages.REPLAYS_PATH}/2")
    assert page.status_code == 200
    body = page.text.split('class="tbl"', 1)[-1]
    assert body.index("Viper") < body.index("Jester"), \
        "the aircraft are not in the order the recording created them"
    assert "Sunday pair" in page.text
    assert f"{site_pages.REPLAYS_PATH}/2/download" in html.unescape(page.text)


@pytest.mark.asyncio
async def test_a_flight_states_its_instant_in_utc_beside_the_mission_time(bus, config_dir):
    """The mission-time offset stays, and the same moment is printed in UTC under it.

    The double's recording was written at 20:00:00, so its Viper joined 60 s later at 20:01:00 —
    the figure a reporter's wall clock would show.
    """
    app, _ = build(config_dir)
    page = await _page(app, f"{site_pages.REPLAYS_PATH}/2")
    assert page.status_code == 200
    assert "20:01:00 UTC" in page.text, "the flight's join carries no UTC clock"
    assert "20:05:00 UTC" in page.text and "20:15:00 UTC" in page.text


def test_a_flight_across_midnight_states_its_utc_day():
    """A flight that lands on another UTC day than the recording prints the day too — a bare clock
    would read as the wrong date."""
    model = site_replays.record_view(
        {"recording": {"id": 1, "recording_time": "2024-06-30T23:50:00"},
         "aircraft": [{"object_id": 7, "created_offset": 900.0, "deleted_offset": 1800.0}]},
        object())
    track = model["aircraft"][0]
    assert track["joined"] == "15:00"
    assert track["joined_utc"] == "2024-07-01 00:05:00 UTC"
    assert track["left_utc"] == "2024-07-01 00:20:00 UTC"


def test_a_recording_with_no_wall_clock_states_no_utc():
    """``ReferenceTime`` is the mission's own clock, so a file carrying only that gets no UTC line
    rather than an hour the flight never flew at."""
    model = site_replays.record_view(
        {"recording": {"id": 1, "reference_time": "2023-07-26T06:29:30"},
         "aircraft": [{"object_id": 7, "created_offset": 30.0, "deleted_offset": 120.0}]},
        object())
    track = model["aircraft"][0]
    assert track["joined"] == "0:30" and track["joined_utc"] == ""
    assert track["left_utc"] == ""


def test_a_zone_aware_recording_time_is_read_as_utc():
    """A stored stamp that arrives zone-aware is converted before the offsets are added."""
    model = site_replays.record_view(
        {"recording": {"id": 1, "recording_time": "2024-06-30T22:00:00+02:00"},
         "aircraft": [{"object_id": 7, "created_offset": 60.0}]},
        object())
    assert model["aircraft"][0]["joined_utc"] == "20:01:00 UTC"


@pytest.mark.asyncio
async def test_a_long_mission_name_breaks_under_its_underscores(bus, config_dir, monkeypatch):
    """A mission name is one unbroken token, so the heading must offer a break at every underscore:
    otherwise it runs out of its column and prints underneath the date beside it."""
    original = site_reads.replay_recording

    async def long_name(site, pool, recording_id):
        row = await original(site, pool, recording_id)
        if row is not None:
            row["recording"]["title"] = "SERVER_1_OPERATION_URBAN_THUNDER V7.7.99"
        return row

    monkeypatch.setattr(site_reads, "replay_recording", long_name)
    app, _ = build(config_dir)
    page = await _page(app, f"{site_pages.REPLAYS_PATH}/2")

    assert page.status_code == 200
    assert "SERVER_<wbr>1_<wbr>OPERATION_<wbr>URBAN_<wbr>THUNDER V7.7.99" in page.text


@pytest.mark.asyncio
async def test_the_pilot_box_offers_the_names_the_recordings_carry(bus, config_dir):
    """The filter's suggestions come from the recordings themselves — the same contains comparison
    the list makes, so a name offered always narrows the list it came from."""
    app, _ = build(config_dir)
    answer = await _page(app, f"{site_pages.REPLAYS_PATH}/pilots.json?q=vi")

    assert answer.status_code == 200
    assert [row["name"] for row in answer.json()["pilots"]] == ["Viper"]


@pytest.mark.asyncio
async def test_the_pilot_box_offers_no_name_of_another_sites_recording(bus, config_dir):
    app, _ = build(config_dir)
    answer = await _page(app, f"{site_pages.REPLAYS_PATH}/pilots.json?q=else")

    assert answer.json()["pilots"] == []


@pytest.mark.asyncio
async def test_the_pilot_box_answers_nothing_for_one_character(bus, config_dir):
    """A lone letter names almost every pilot: the route runs no statement for it."""
    app, _ = build(config_dir)
    answer = await _page(app, f"{site_pages.REPLAYS_PATH}/pilots.json?q=v")

    assert answer.json()["pilots"] == []


@pytest.mark.asyncio
async def test_the_library_pilot_box_carries_its_suggestion_source(bus, config_dir):
    app, _ = build(config_dir)
    page = await _page(app, site_pages.REPLAYS_PATH)

    assert "/pilots.json" in page.text
    assert "data-search-fill" in page.text
    # the top bar's own "Find a pilot" box NAVIGATES: it must not be turned into a filter box
    assert page.text.count("data-search-fill") == 1


@pytest.mark.asyncio
async def test_the_recording_page_filters_its_flights_by_pilot(bus, config_dir):
    """The table filters in place: a box with the recording's own names, and each name a drilldown."""
    app, _ = build(config_dir)
    page = await _page(app, f"{site_pages.REPLAYS_PATH}/2")

    assert page.status_code == 200
    assert 'data-table-filter="#flights"' in page.text
    assert '<table class="tbl" id="flights">' in page.text
    assert '<option value="Viper">' in page.text and '<option value="Jester">' in page.text
    assert 'data-filter-pilot="Viper"' in page.text


@pytest.mark.asyncio
async def test_a_recording_of_another_site_answers_not_found(bus, config_dir):
    app, _ = build(config_dir)
    other = await _page(app, f"{site_pages.REPLAYS_PATH}/3")
    missing = await _page(app, f"{site_pages.REPLAYS_PATH}/999")
    assert other.status_code == 404 and missing.status_code == 404
    assert site_replays.NOT_FOUND in other.text


@pytest.mark.asyncio
async def test_each_aircraft_row_offers_its_own_flight_download(bus, config_dir):
    """Every aircraft row links that flight's clip; the whole-recording link is still there."""
    app, _ = build(config_dir)
    body = html.unescape((await _page(app, f"{site_pages.REPLAYS_PATH}/2")).text)
    for track in RECORDINGS[1]["aircraft"]:
        assert (f"{site_pages.REPLAYS_PATH}/2/download?"
                f"{site_replays.FLIGHT_PARAM}={track['object_id']}") in body
    assert f'href="{site_pages.REPLAYS_PATH}/2/download"' in body,\
        "the whole-recording download is gone"


@pytest.mark.asyncio
async def test_every_download_link_disowns_a_following_crawler(bus, config_dir):
    """Every link that STARTS a transfer carries ``rel="nofollow"``: one recording page draws one
    per aircraft, and a crawler that follows them all opens one trim per row."""
    app, _ = build(config_dir)
    text = html.unescape((await _page(app, f"{site_pages.REPLAYS_PATH}/2")).text)
    anchors = re.findall(r'<a\b[^>]*href="[^"]*/download[^"]*"[^>]*>', text)
    assert len(anchors) == len(RECORDINGS[1]["aircraft"]) + 1, \
        f"the page does not draw one download link per flight plus the file: {anchors}"
    assert [anchor for anchor in anchors if 'rel="nofollow"' not in anchor] == [], \
        "a download link a crawler would follow"


# --------------------------------------------------------------------------- the clip's offer
#: The sentence the page prints when it does not offer a per-flight clip. It is the template's own
#: ``{% trans %}`` msgid, so this constant is a second spelling of it — the pin is what keeps the two
#: together.
NO_CLIP_SENTENCE = ("This recording is too long to trim one flight out of it quickly, so only the "
                    "whole file is offered here. Download it above and trim it in Tacview.")


def _checkpointed(bus, *recording_ids: int) -> None:
    """Give the stub a checkpoint table holding a row for each of *recording_ids*."""
    bus.apool.tables.add("tacview_checkpoints")
    bus.apool.checkpoints = set(recording_ids)


def _flight_links(text: str) -> list[str]:
    """Every per-flight clip address the page draws."""
    return re.findall(rf"{re.escape(site_pages.REPLAYS_PATH)}/\d+/download\?"
                      rf"{re.escape(site_replays.FLIGHT_PARAM)}=\d+", html.unescape(text))


@pytest.mark.asyncio
async def test_a_long_recording_without_a_checkpoint_is_not_offered_its_clip(bus, config_dir):
    """The clip is drawn only when it is cheap: this recording is long and carries no checkpoint, so
    its page offers the whole file alone (and says why)."""
    _checkpointed(bus, 1)     # the table holds a row — for another recording, not this one
    app, _ = build(config_dir)
    page = await _page(app, f"{site_pages.REPLAYS_PATH}/2")

    assert page.status_code == 200
    assert _flight_links(page.text) == [], "the page offered a clip it cannot trim cheaply"
    assert page.text.count(NO_CLIP_SENTENCE) == 1, \
        "the page hid the clip and said nothing (or said it once per row) about it"
    assert f'href="{site_pages.REPLAYS_PATH}/2/download"' in html.unescape(page.text), \
        "the whole-recording download is gone"
    rows = page.text.split('class="tbl"', 1)[-1].split("</table>", 1)[0]
    assert rows.count(f'href="{site_pages.REPLAYS_PATH}/2/download"') == \
        len(RECORDINGS[1]["aircraft"]), "a flight row lost its whole-file action"


@pytest.mark.asyncio
async def test_the_same_recording_is_offered_its_clip_once_it_carries_a_checkpoint(bus, config_dir):
    """A stored checkpoint is what makes the clip cheap, and the very same recording then links it."""
    _checkpointed(bus, 1, 2)
    app, _ = build(config_dir)
    page = await _page(app, f"{site_pages.REPLAYS_PATH}/2")

    links = _flight_links(page.text)
    for track in RECORDINGS[1]["aircraft"]:
        assert f"{site_pages.REPLAYS_PATH}/2/download?{site_replays.FLIGHT_PARAM}=" \
               f"{track['object_id']}" in links
    assert NO_CLIP_SENTENCE not in page.text


@pytest.mark.asyncio
async def test_a_short_recording_is_offered_its_clip_without_a_checkpoint(bus, config_dir):
    """A recording no longer than ``CLIP_READY_SECONDS`` is scanned whole quickly, so its clip is
    offered even with no checkpoint at all — the boundary value included."""
    _checkpointed(bus, 1)
    bus.apool.recordings = [dict(RECORDINGS[1], duration=site_replays.CLIP_READY_SECONDS)]
    app, _ = build(config_dir)
    page = await _page(app, f"{site_pages.REPLAYS_PATH}/2")

    assert len(_flight_links(page.text)) == len(RECORDINGS[1]["aircraft"])
    assert NO_CLIP_SENTENCE not in page.text


@pytest.mark.asyncio
async def test_an_empty_checkpoint_table_still_offers_every_clip(bus, config_dir):
    """A checkpoint table with no row at all means checkpoints are off or nothing is indexed yet:
    the page keeps offering every clip exactly as it does before the feature."""
    _checkpointed(bus)        # present, and empty
    app, _ = build(config_dir)
    page = await _page(app, f"{site_pages.REPLAYS_PATH}/2")

    assert len(_flight_links(page.text)) == len(RECORDINGS[1]["aircraft"])
    assert NO_CLIP_SENTENCE not in page.text


@pytest.mark.asyncio
async def test_a_clip_url_a_visitor_holds_still_answers_on_a_checkpoint_free_recording(
        bus, config_dir, tmp_path):
    """The OFFER is what narrows; the ROUTE is not gated. A ``?flight=`` address already in
    circulation answers its clip on a checkpoint-free recording exactly as before."""
    _checkpointed(bus, 1)
    root, _acmi = _export(tmp_path)
    bus.apool.recordings = [_with_flight(root)]
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download?"
                                  f"{site_replays.FLIGHT_PARAM}={FLIGHT_OBJECT_ID}")

    assert response.status_code == 200, \
        f"a held clip address answered {response.status_code} on a checkpoint-free recording"
    assert response.content, "the route answered 200 with an empty body"


# --------------------------------------------------------------------------- the download

@pytest.mark.asyncio
async def test_the_download_answers_the_files_bytes(bus, config_dir, tmp_path):
    """The whole file, in bounded windows, as an attachment."""
    export = tmp_path / "export"
    (export / "2024-06").mkdir(parents=True)
    payload = b"FileType=text/acmi/tacview\n" + b"x" * (site_replays.DOWNLOAD_CHUNK * 2 + 17)
    (export / "2024-06" / "rec-2.acmi").write_bytes(payload)
    bus.apool.recordings = [dict(RECORDINGS[1], root=str(export), path="2024-06/rec-2.acmi")]
    fake = FakeNode()
    bus.node.all_nodes = {"NODE-1": fake}
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download")
    assert response.status_code == 200
    assert response.content == payload
    assert response.headers["content-disposition"] == 'attachment; filename="rec-2.acmi"'
    assert response.headers["content-type"] == site_replays.DOWNLOAD_MEDIA_TYPE
    # the first call is the 4-byte probe that decides whether the file is a live archive; the body
    # then follows in bounded windows, in order, from offset 0
    offsets = [offset for _path, offset in fake.calls]
    assert offsets == [0, 0, site_replays.DOWNLOAD_CHUNK, site_replays.DOWNLOAD_CHUNK * 2], \
        f"the file was not read window by window: {fake.calls}"


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ['rec"x.acmi', "rec\nx.acmi", "Übung-1.acmi"],
                         ids=["quote", "newline", "non-ascii"])
async def test_a_hostile_stored_name_still_answers_a_legal_header(bus, config_dir, tmp_path, stored):
    """The recording's stored name is not header material: the header stays legal and readable."""
    if os.name == "nt" and any(ch in '<>:"/\\|?*' or ord(ch) < 32 for ch in stored):
        pytest.skip("a file name with this character cannot exist on Windows; "
                    "test_http_names.py pins the header builder for it directly")
    export = tmp_path / "export"
    (export / "2024-06").mkdir(parents=True)
    (export / "2024-06" / stored).write_bytes(b"FileType=text/acmi/tacview\n")
    bus.apool.recordings = [dict(RECORDINGS[1], root=str(export), path=f"2024-06/{stored}")]
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    app, _ = build(config_dir)

    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download")

    assert response.status_code == 200
    header = response.headers["content-disposition"]
    assert "\r" not in header and "\n" not in header, repr(header)
    assert header.count('"') == 2, f"a bare quote reached the header: {header!r}"
    assert "filename*=UTF-8''" in header, header


@pytest.mark.asyncio
async def test_a_recording_whose_file_is_gone_answers_not_found(bus, config_dir, tmp_path):
    """A row can outlive its file: the index kept the recording, the exporter rotated it away.

    The route's first window is its own proof that the file is there, so its absence must answer the
    site's not-found document naming the file — not raise through the ASGI handler as a 500.
    """
    export = tmp_path / "export"
    (export / "2024-06").mkdir(parents=True)
    bus.apool.recordings = [dict(RECORDINGS[1], root=str(export),
                                 path="2024-06/never-written.acmi")]
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download")
    assert response.status_code == 404
    assert site_replays.GONE in html.unescape(response.text)


@pytest.mark.asyncio
async def test_the_download_refuses_a_path_that_leaves_the_root(bus, config_dir, tmp_path):
    """A stored path that climbs out of the recorded root names no file this site indexed."""
    export = tmp_path / "export"
    export.mkdir()
    (tmp_path / "secret.acmi").write_bytes(b"not yours")
    bus.apool.recordings = [dict(RECORDINGS[1], root=str(export), path="../secret.acmi")]
    fake = FakeNode()
    bus.node.all_nodes = {"NODE-1": fake}
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download")
    assert response.status_code == 404
    assert fake.calls == [], "a refused path still asked a node for a window"
    assert site_replays.file_path(str(export), "../secret.acmi") is None
    assert site_replays.file_path(str(export), "/etc/passwd") is None
    assert site_replays.file_path(str(export), "C:/Windows/win.ini") is None


@pytest.mark.asyncio
async def test_the_download_of_another_sites_recording_answers_not_found(bus, config_dir):
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/3/download")
    assert response.status_code == 404


# --------------------------------------------------------------------------- one flight

#: the fixture recording's aircraft 7: it joins at 30 s and is gone at 120 s.
FLIGHT_OBJECT_ID = 7
FLIGHT_CREATED = 30.0
FLIGHT_LEFT = 120.0


def _export(tmp_path, ident: int = 2) -> tuple[Path, Path]:
    """A real ACMI under an export root, and that file's own path."""
    root = tmp_path / "export"
    (root / "2024-06").mkdir(parents=True)
    path = root / "2024-06" / f"rec-{ident}.acmi"
    write_acmi(path)
    return root, path


def _with_flight(root, *, ident: int = 2, pilot: str = "Pilot07",
                 object_id: int = FLIGHT_OBJECT_ID) -> dict:
    """A recording row whose one aircraft is the fixture's object 7."""
    return dict(RECORDINGS[1], id=ident, root=str(root), path=f"2024-06/rec-{ident}.acmi",
                aircraft=[{"object_id": object_id, "type": "F-16C_50", "name": "F-16C_50",
                           "pilot": pilot, "group_name": "Green",
                           "created_offset": FLIGHT_CREATED, "deleted_offset": FLIGHT_LEFT}])


@pytest.mark.asyncio
async def test_the_flight_download_is_that_aircrafts_trimmed_window(bus, config_dir, tmp_path):
    """One aircraft's clip: the recording's format lines, a moved reference time, and exactly the
    bytes ``trim()`` writes for the same window — re-indexed to the aircraft it was cut for."""
    root, acmi = _export(tmp_path)
    bus.apool.recordings = [_with_flight(root)]
    fake = FakeNode()
    bus.node.all_nodes = {"NODE-1": fake}
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download?"
                                  f"{site_replays.FLIGHT_PARAM}={FLIGHT_OBJECT_ID}")
    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="rec-2-Pilot07.acmi"'
    assert response.headers["content-type"] == site_replays.DOWNLOAD_MEDIA_TYPE
    body = response.content
    assert body.startswith(b"\xef\xbb\xbfFileType=text/acmi/tacview\nFileVersion=2.2\n")
    assert "ReferenceTime=2026-12-01T19:00:20Z" in body.decode("utf-8-sig")

    expected = tmp_path / "expected.acmi"
    trim(acmi, expected, FLIGHT_CREATED - site_replays.FLIGHT_MARGIN,
         FLIGHT_LEFT + site_replays.FLIGHT_MARGIN)
    assert body == expected.read_bytes(), "the streamed clip is not trim()'s own window"

    clip = tmp_path / "clip.acmi"
    clip.write_bytes(body)
    tracks = {track.id: track for track in scan(clip).tracks}
    assert set(tracks) == {1, 2, 6, 7}, "the clip does not re-index to the window's aircraft"
    assert tracks[FLIGHT_OBJECT_ID].pilot == "Pilot07"
    # the aircraft joins ten seconds into the clip, so its own frame is kept as a later frame
    assert tracks[FLIGHT_OBJECT_ID].created_offset == site_replays.FLIGHT_MARGIN
    assert len(fake.calls) == 1, f"the clip was not read window by window: {fake.calls}"


@pytest.mark.asyncio
async def test_the_flight_download_of_a_zipped_recording_is_the_same_clip(bus, config_dir, tmp_path):
    """A ``.zip.acmi`` is what DCS writes with compression on, and the clip must be cut from the
    member's TEXT — a plain fixture cannot show this: the archive's own bytes are not ACMI."""
    root = tmp_path / "export"
    (root / "2024-06").mkdir(parents=True)
    plain = tmp_path / "plain.acmi"
    write_acmi(plain)
    zipped = root / "2024-06" / "rec-2.zip.acmi"
    with zipfile.ZipFile(zipped, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("recording.acmi", Path(plain).read_bytes())
    row = _with_flight(root)
    row["path"] = "2024-06/rec-2.zip.acmi"
    bus.apool.recordings = [row]
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download?"
                                  f"{site_replays.FLIGHT_PARAM}={FLIGHT_OBJECT_ID}")
    assert response.status_code == 200, f"a zipped recording answered {response.status_code}"
    expected = tmp_path / "expected.acmi"
    trim(plain, expected, FLIGHT_CREATED - site_replays.FLIGHT_MARGIN,
         FLIGHT_LEFT + site_replays.FLIGHT_MARGIN)
    assert response.content == expected.read_bytes(), \
        "the clip was cut from the archive's bytes, not from its ACMI member"


@pytest.mark.asyncio
async def test_a_flight_still_trims_when_the_file_arrives_in_many_windows(bus, config_dir, tmp_path,
                                                                          monkeypatch):
    """The window size is the primitive's, not the test's: many small windows must still produce
    one clip, byte for byte."""
    monkeypatch.setattr(site_replays, "DOWNLOAD_CHUNK", 7)
    root, acmi = _export(tmp_path)
    bus.apool.recordings = [_with_flight(root)]
    fake = FakeNode()
    bus.node.all_nodes = {"NODE-1": fake}
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download?"
                                  f"{site_replays.FLIGHT_PARAM}={FLIGHT_OBJECT_ID}")
    assert response.status_code == 200
    expected = tmp_path / "expected.acmi"
    trim(acmi, expected, FLIGHT_CREATED - site_replays.FLIGHT_MARGIN,
         FLIGHT_LEFT + site_replays.FLIGHT_MARGIN)
    assert response.content == expected.read_bytes()
    assert len(fake.calls) > 10, f"the clip was not read window by window: {fake.calls}"


@pytest.mark.asyncio
async def test_a_flight_the_recording_does_not_carry_answers_not_found(bus, config_dir, tmp_path):
    root, _acmi = _export(tmp_path)
    bus.apool.recordings = [_with_flight(root)]
    fake = FakeNode()
    bus.node.all_nodes = {"NODE-1": fake}
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download?flight=99")
    assert response.status_code == 404
    assert site_replays.NOT_FOUND in response.text
    assert fake.calls == [], "a flight this recording does not carry still read the file"


@pytest.mark.asyncio
async def test_a_stale_flight_window_answers_not_found_not_an_empty_file(bus, config_dir, tmp_path):
    """An index row left behind by a replaced file: its window starts past the last frame.

    The trim refuses such a window, and the route must answer the not-found document — never a 200
    whose body is empty, which a player would save as a zero-byte ``.acmi`` with no error.
    """
    root, _acmi = _export(tmp_path)
    stale = _with_flight(root)
    stale["aircraft"][0].update({"created_offset": 5000.0, "deleted_offset": 5100.0})
    bus.apool.recordings = [stale]
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download?"
                                  f"{site_replays.FLIGHT_PARAM}={FLIGHT_OBJECT_ID}")
    assert response.status_code == 404, \
        f"a window past the last frame answered {response.status_code} " \
        f"with {len(response.content)} bytes"
    assert site_replays.NOT_FOUND in response.text


@pytest.mark.asyncio
async def test_a_flight_whose_window_trims_answers_its_clip(bus, config_dir, tmp_path):
    """The control beside the stale row: a window inside the file answers 200 and its bytes
    re-index to the aircraft the clip was cut for."""
    root, _acmi = _export(tmp_path)
    bus.apool.recordings = [_with_flight(root)]
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download?"
                                  f"{site_replays.FLIGHT_PARAM}={FLIGHT_OBJECT_ID}")
    assert response.status_code == 200
    assert response.content, "a clip that trims must not answer an empty body"
    clip = tmp_path / "control.acmi"
    clip.write_bytes(response.content)
    tracks = {track.id: track for track in scan(clip).tracks}
    assert tracks[FLIGHT_OBJECT_ID].pilot == "Pilot07"


@pytest.mark.asyncio
async def test_a_flight_on_another_sites_recording_answers_not_found(bus, config_dir):
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/3/download?flight=1")
    assert response.status_code == 404
    assert site_replays.NOT_FOUND in response.text


@pytest.mark.asyncio
async def test_without_a_flight_the_whole_recording_still_downloads(bus, config_dir, tmp_path):
    """The control: no ``flight`` in the query still hands over the whole file, byte for byte."""
    root, acmi = _export(tmp_path)
    bus.apool.recordings = [_with_flight(root)]
    fake = FakeNode()
    bus.node.all_nodes = {"NODE-1": fake}
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download")
    assert response.status_code == 200
    assert response.content == acmi.read_bytes()
    assert response.headers["content-disposition"] == 'attachment; filename="rec-2.acmi"'


# --------------------------------------------------------------------------- a clip's sign-in
#
# The clip queue is filled by anonymous traffic — an in-app browser proxied through an edge address,
# a link-preview fetcher enumerating one download per aircraft — and no address tells those from a
# person. So a ``?flight=`` request answers the site's own DOOR to a visitor who is not signed in,
# with the SAME address (query included) as its return target. The recording page advertises NO
# per-flight link at all to that visitor: the clip column keeps the flight's own label as text, and
# one sentence above the table names the sign-in the shell's header already draws — a page nobody
# can follow a per-flight link off. The whole file stays public, and an installation with no door
# keeps clips public too.

#: the ONE sentence a signed-out visitor is offered where the per-flight links would be — the
#: template's own msgid, so this constant is a second spelling of it.
CLIP_SIGN_IN_SENTENCE = "Sign in to view and download individual recordings."

#: the addresses that ARE a sign-in door: the Discord OAuth start and the login page it renders.
DOOR_PATHS = (discord_oauth.START_PATH, auth_routes.LOGIN_PATH)


def _page_anchors(text: str) -> list[str]:
    """Every anchor the page's own content draws, HTML entities undone.

    The shell's top bar is left out: it carries the site's Sign in button for every signed-out
    visitor, by design, and that is not a link the page drew per flight.
    """
    return [html.unescape(href) for href in
            re.findall(r'<a\b[^>]*\bhref="([^"]*)"', _body(text))]


def _door_hrefs(text: str) -> list[str]:
    """Every sign-in door the page's own content draws."""
    return [href for href in _page_anchors(text) if urlsplit(href).path in DOOR_PATHS]


def _per_flight_hrefs(text: str) -> list[str]:
    """Every per-flight clip address the page's own content draws — the door-free spelling."""
    return [href for href in _page_anchors(text)
            if f"{site_replays.FLIGHT_PARAM}=" in urlsplit(href).query]


def _flight_label(track: dict) -> str:
    """The text the clip column carries for one row when the clip is not a link."""
    joined = site_replays._offset_label(track["created_offset"])
    left = site_replays._offset_label(track["deleted_offset"])
    return f"{track['pilot']} · {joined}–{left}"


def _return_target(href: str) -> str:
    """The address a door sends the visitor back to, decoded."""
    return parse_qs(urlsplit(href).query)["next"][0]


def _clip_url(ident: int = 2) -> str:
    return (f"{site_pages.REPLAYS_PATH}/{ident}/download?"
            f"{site_replays.FLIGHT_PARAM}={FLIGHT_OBJECT_ID}")


def _clip_ready(bus, tmp_path) -> FakeNode:
    """A real fixture recording with one aircraft, its node double, and the row that indexes it."""
    root, _acmi = _export(tmp_path)
    bus.apool.recordings = [_with_flight(root)]
    fake = FakeNode()
    bus.node.all_nodes = {"NODE-1": fake}
    return fake


@pytest.mark.asyncio
async def test_a_signed_out_clip_request_answers_the_door_and_no_clip_bytes(bus, config_dir,
                                                                           tmp_path):
    """307 to the site's own door, whose target is the SAME address and query — never a byte."""
    fake = _clip_ready(bus, tmp_path)
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        before = len(bus.apool.calls)
        response = await http.get(_clip_url())

    assert response.status_code == 307, \
        f"a signed-out clip request answered {response.status_code}, not the door"
    assert fake.calls == [], "the node was asked for the clip before the visitor signed in"
    assert len(bus.apool.calls) == before, "the clip route read a row before the visitor signed in"
    assert response.content == b"", f"the redirect carried a body: {response.content[:80]!r}"
    href = response.headers["location"]
    assert _return_target(href) == _clip_url(), \
        f"the door returns the visitor to {_return_target(href)!r}, not to the clip"


@pytest.mark.asyncio
async def test_a_signed_in_clip_request_answers_the_clip(bus, config_dir, tmp_path):
    """The control: the same address, signed in, answers the trim's own bytes with a 200."""
    _clip_ready(bus, tmp_path)
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        await _login(http)
        response = await http.get(_clip_url())

    assert response.status_code == 200, f"a signed-in clip request answered {response.status_code}"
    assert response.headers["content-disposition"] == 'attachment; filename="rec-2-Pilot07.acmi"'
    clip = tmp_path / "signed-in.acmi"
    clip.write_bytes(response.content)
    tracks = {track.id: track for track in scan(clip).tracks}
    assert tracks[FLIGHT_OBJECT_ID].pilot == "Pilot07", "the clip is not the flight's own window"


@pytest.mark.asyncio
async def test_the_recording_page_draws_no_per_flight_link_for_a_signed_out_visitor(
        bus, config_dir):
    """No ``?flight=`` address and no door anchor in the page's own content — and the flight facts
    stay, as text, with one sentence naming the sign-in the header already offers."""
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        page = await http.get(f"{site_pages.REPLAYS_PATH}/2")

    assert page.status_code == 200
    body = html.unescape(_body(page.text))
    assert _per_flight_hrefs(page.text) == [], \
        f"the signed-out page still draws per-flight clip addresses: {_per_flight_hrefs(page.text)}"
    assert f"{site_replays.FLIGHT_PARAM}=" not in body, \
        "a per-flight address survives on the signed-out page without being an anchor"
    assert _door_hrefs(page.text) == [], \
        f"the signed-out page draws a sign-in door of its own: {_door_hrefs(page.text)}"
    assert page.text.count(CLIP_SIGN_IN_SENTENCE) == 1, \
        "the page does not carry the one sign-in sentence, once"
    assert not re.search(r"<a\b[^>]*>[^<]*" + re.escape(CLIP_SIGN_IN_SENTENCE), page.text), \
        "the sign-in sentence is drawn inside an anchor"
    # the flight facts are still ON the page: each row keeps its own label as text, in no anchor
    for track in RECORDINGS[1]["aircraft"]:
        label = _flight_label(track)
        assert f">{label}</span>" in body, f"row of {track['pilot']} lost its label text"
    # the whole file is public and stays drawn
    assert f'href="{site_pages.REPLAYS_PATH}/2/download"' in body, \
        "the whole-recording download went behind the sign-in with the clip"


@pytest.mark.asyncio
async def test_a_signed_in_visitor_keeps_the_clip_link_the_page_draws_today(bus, config_dir):
    """The control: signed in, every row that offers a clip carries the clip's own address, and no
    sign-in sentence is drawn at all."""
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        await _login(http)
        page = await http.get(f"{site_pages.REPLAYS_PATH}/2")

    assert page.status_code == 200
    assert CLIP_SIGN_IN_SENTENCE not in page.text, "a signed-in visitor is still asked to sign in"
    assert _door_hrefs(page.text) == [], "a signed-in visitor is still offered a door"
    links = _per_flight_hrefs(page.text)
    for track in RECORDINGS[1]["aircraft"]:
        assert (f"{site_pages.REPLAYS_PATH}/2/download?{site_replays.FLIGHT_PARAM}="
                f"{track['object_id']}") in links, \
            f"the signed-in page lost flight {track['object_id']}'s clip link"


@pytest.mark.asyncio
async def test_the_sign_in_sentence_is_read_before_the_flights_table(bus, config_dir):
    """The sentence sits above the table's column headings, under the flights heading, so a
    signed-out visitor learns why nothing is clickable before reading any row."""
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        page = await http.get(f"{site_pages.REPLAYS_PATH}/2")

    assert page.status_code == 200
    body = _body(page.text)
    heading = body.index("Aircraft in this recording")
    sentence = body.index(CLIP_SIGN_IN_SENTENCE)
    table = body.index('id="flights"')
    assert heading < sentence < table, \
        (f"document order is heading@{heading}, sentence@{sentence}, table@{table} — "
         "the sentence is not read between the heading and the table")
    assert f'<p class="note" id="flights-sign-in">' in body, \
        "the sentence lost its own id or its note class"


@pytest.mark.asyncio
async def test_a_signed_in_page_draws_no_place_for_the_sign_in_sentence(bus, config_dir):
    """The control: signed in, the paragraph is absent altogether — not hidden, not empty."""
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        await _login(http)
        page = await http.get(f"{site_pages.REPLAYS_PATH}/2")

    assert page.status_code == 200
    assert 'id="flights-sign-in"' not in page.text, \
        "a signed-in page still draws the sign-in paragraph"
    assert CLIP_SIGN_IN_SENTENCE not in page.text


@pytest.mark.asyncio
async def test_the_whole_file_download_answers_a_signed_out_visitor(bus, config_dir, tmp_path):
    """The recording itself is public on a gated installation: no ``flight``, no door."""
    root, acmi = _export(tmp_path)
    bus.apool.recordings = [_with_flight(root)]
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download")

    assert response.status_code == 200, \
        f"the whole-file download answered a signed-out visitor {response.status_code}"
    assert response.content == acmi.read_bytes()


@pytest.mark.asyncio
async def test_an_installation_with_no_door_keeps_the_clip_public(bus, config_dir, tmp_path):
    """No door to offer: gating the clip there would make every one of them unreachable, so a
    signed-out visitor is answered exactly as before the gate."""
    _clip_ready(bus, tmp_path)
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        response = await http.get(_clip_url())
        page = await http.get(f"{site_pages.REPLAYS_PATH}/2")

    assert response.status_code == 200, \
        f"an installation with no door answered the clip {response.status_code}"
    assert response.content, "the clip answered 200 with an empty body"
    assert _flight_links(page.text), "an installation with no door stopped drawing the clip links"
    assert CLIP_SIGN_IN_SENTENCE not in page.text


@pytest.mark.asyncio
async def test_an_installation_with_no_door_says_so_once_per_start(bus, config_dir, caplog,
                                                                  monkeypatch):
    """One DEBUG line, once: the operator learns why clips are still public, and the log does not
    carry that line per request."""
    app, _ = build(config_dir)
    caplog.set_level(logging.DEBUG, logger=site_replays.log.name)
    monkeypatch.setattr(site_replays, "_NO_DOOR_NOTED", False)
    async with asgi_client(app) as http:
        for _ in range(3):
            await http.get(f"{site_pages.REPLAYS_PATH}/2")
    lines = [record.getMessage() for record in caplog.records
             if "enables no sign-in door" in record.getMessage()]
    assert len(lines) == 1, f"the no-door note was written {len(lines)} times"
    assert lines[0].startswith("Replays: "), lines[0]
    assert "per-flight clips stay public" in lines[0], lines[0]


@pytest.mark.asyncio
async def test_a_signed_in_visitor_is_still_held_by_the_offer_gate(bus, config_dir):
    """The gate is not weakened by the login: a clip too expensive to trim is offered to nobody."""
    _checkpointed(bus, 1)     # a checkpoint row exists — for another recording, not this one
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        await _login(http)
        page = await http.get(f"{site_pages.REPLAYS_PATH}/2")

    assert page.status_code == 200
    assert _flight_links(page.text) == [], "the login overrode the clip's offer gate"
    assert CLIP_SIGN_IN_SENTENCE not in page.text, \
        "a clip that is not offered was sold as a sign-in"
    assert page.text.count(NO_CLIP_SENTENCE) == 1


# --------------------------------------------------------------------------- a busy refusal


def _busy_transfer(message: str = "16 transfers are already waiting for a clip slot"):
    """A ``prepare`` that refuses the way a saturated clip surface does."""
    async def prepare(*_args, **_kwargs):
        raise site_replays.TransferBusy(message)

    return prepare


async def _refusal_lines(bus, config_dir, monkeypatch, caplog, tmp_path, *,
                         address=("198.51.100.24", 41234), agent=""):
    """Ask for one flight clip from *address* with *agent*, and answer the warning it logged."""
    root = tmp_path / "export"
    (root / "2024-06").mkdir(parents=True, exist_ok=True)
    write_acmi(root / "2024-06" / "rec-2.acmi")
    bus.apool.recordings = [_with_flight(root)]
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    monkeypatch.setattr(site_replays, "prepare", _busy_transfer())
    caplog.clear()
    app, _ = build(config_dir)
    headers = {"User-Agent": agent} if agent else {}
    transport = httpx.ASGITransport(app=app, client=address)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as http:
        response = await http.get(f"{site_pages.REPLAYS_PATH}/2/download?"
                                  f"{site_replays.FLIGHT_PARAM}={FLIGHT_OBJECT_ID}",
                                  headers=headers)
    assert response.status_code == 503, f"a busy clip surface answered {response.status_code}"
    assert response.text == site_replays.BUSY
    lines = [record.getMessage() for record in caplog.records
             if "cannot be handed over yet" in record.getMessage()]
    assert len(lines) == 1, f"the refusal was not logged once: {lines}"
    return lines[0]


@pytest.mark.asyncio
async def test_a_busy_clip_refusal_names_the_socket_address_and_the_agent(bus, config_dir,
                                                                         monkeypatch, caplog,
                                                                         tmp_path):
    """One line then says WHO asked: the socket address and the UA, so a queue of sixteen names a
    source instead of a mystery."""
    caplog.set_level(logging.WARNING)
    line = await _refusal_lines(bus, config_dir, monkeypatch, caplog, tmp_path,
                                agent="TacviewCrawler/1.0 (+https://example.invalid)")
    assert "198.51.100.24" in line, f"the refusal named no client: {line}"
    assert "TacviewCrawler/1.0" in line, f"the refusal named no agent: {line}"
    assert "16 transfers are already waiting" in line


@pytest.mark.asyncio
async def test_a_hostile_agent_is_one_truncated_printable_line(bus, config_dir, monkeypatch,
                                                               caplog, tmp_path):
    """A UA carrying CRLF or a wall of text cannot forge a log line or flood it: it comes out as ONE
    printable line, cut to :data:`site_pages.REQUESTER_MAX` characters."""
    caplog.set_level(logging.WARNING)
    agent = 'Mozilla/5.0\r\nWARNING forged line\r\n\t"quoted"' + "A" * 400 + "\r\n"
    line = await _refusal_lines(bus, config_dir, monkeypatch, caplog, tmp_path, agent=agent)

    assert "\n" not in line and "\r" not in line, f"the refusal broke the log's line: {line!r}"
    printed = re.search(r'"([^"]*)"', line)
    assert printed is not None, f"the refusal carries no quoted agent: {line!r}"
    assert len(printed.group(1)) <= site_pages.REQUESTER_MAX
    assert printed.group(1).startswith("Mozilla/5.0 WARNING forged line"), \
        f"the UA's own text was dropped, not sanitised: {printed.group(1)!r}"
    assert "AAAA" in printed.group(1), "the UA was emptied instead of truncated"
    assert all(" " <= char <= "~" for char in line), f"a non-printable character survived: {line!r}"


def test_a_agents_non_ascii_and_control_bytes_become_printable():
    """The sanitiser's own pin: raw header bytes outside printable ASCII become spaces, on one line."""
    from starlette.requests import Request

    scope = {"type": "http", "method": "GET", "path": "/", "scheme": "https",
             "server": ("testserver", 443), "query_string": b"", "client": ("203.0.113.9", 1),
             "headers": [(b"user-agent", "B\u00fctcher/2.0\x00\x1b[31m\r\n".encode("latin-1"))]}
    line = site_pages.requester(Request(scope))
    assert line == '203.0.113.9 "B tcher/2.0 [31m"', line
    assert all(" " <= char <= "~" for char in line), f"a non-printable character survived: {line!r}"


@pytest.mark.asyncio
async def test_two_clients_asking_at_once_are_told_apart(bus, config_dir, monkeypatch, caplog,
                                                         tmp_path):
    """The address is the SOCKET's, never a forwarded header: a caller cannot rename itself."""
    caplog.set_level(logging.WARNING)
    first = await _refusal_lines(bus, config_dir, monkeypatch, caplog, tmp_path,
                                 address=("198.51.100.24", 41234), agent="one/1.0")
    second = await _refusal_lines(bus, config_dir, monkeypatch, caplog, tmp_path,
                                  address=("203.0.113.9", 51234), agent="two/2.0")
    assert first != second
    assert "198.51.100.24" in first and "203.0.113.9" not in first
    assert "203.0.113.9" in second and "198.51.100.24" not in second


def test_a_forwarded_header_is_never_the_named_client():
    """``_client_ip``'s rule, held here: the socket address is the only trustworthy one."""
    from starlette.requests import Request

    scope = {"type": "http", "method": "GET", "path": "/", "headers": [
        (b"x-forwarded-for", b"10.6.6.6"), (b"x-real-ip", b"10.6.6.6"),
        (b"user-agent", b"spoof/1.0")], "client": ("203.0.113.9", 51234),
        "server": ("testserver", 443), "scheme": "https", "query_string": b""}
    line = site_pages.requester(Request(scope))
    assert line.startswith("203.0.113.9 "), f"a header named the client: {line}"
    assert "10.6.6.6" not in line


def test_a_flight_name_cannot_carry_a_path_or_a_quote():
    assert site_replays.flight_name("/srv/tacview/2024-06/rec-2.acmi", "Pilot07") == \
        "rec-2-Pilot07.acmi"
    assert site_replays.flight_name("/srv/x/rec-2.acmi", '../Pilot/07"') == "rec-2-Pilot07.acmi"
    assert site_replays.flight_name("rec-2.acmi", "") == "rec-2-flight.acmi"


# --------------------------------------------------------------------------- my tacviews

@pytest.mark.asyncio
async def test_without_the_players_tables_the_page_renders_and_offers_no_mine(bus, config_dir):
    """No mission plugin: the names probe answers nothing, so the control is not drawn."""
    bus.apool.tables = {"tacview_recordings"}
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        await _login(http)
        page = await http.get(site_pages.REPLAYS_PATH)
    assert page.status_code == 200
    assert _row_hrefs(page.text), "the list itself must still render"
    assert "My tacviews" not in page.text


@pytest.mark.asyncio
async def test_signed_out_the_mine_control_is_not_drawn(bus, config_dir):
    app, _ = build(config_dir, door_config())
    page = await _page(app, site_pages.REPLAYS_PATH)
    assert page.status_code == 200
    assert "My tacviews" not in page.text


@pytest.mark.asyncio
async def test_mine_narrows_the_list_to_the_viewers_names(bus, config_dir):
    """The viewer's UCID flew as ``Viper``: only the recordings carrying that name come back."""
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        await _login(http)
        page = await http.get(f"{site_pages.REPLAYS_PATH}?mine=1")
    assert page.status_code == 200
    assert "My tacviews" in page.text
    ids = {href.rsplit("/", 1)[-1] for href in _row_hrefs(page.text)}
    assert ids == {"1", "2"}, f"the mine filter returned {ids}"
    assert all(href for href in _row_hrefs(page.text))


@pytest.mark.asyncio
async def test_mine_prefers_the_ucid_and_only_falls_back_to_the_name(bus, config_dir):
    """A recording flown before a rename is still the viewer's; a name alone is the fallback."""
    bus.apool.recordings = [
        _rec(10, title="Renamed since",
             aircraft=[dict(_aircraft("Totally-Other"), player_ucid="u-root-1")]),
        _rec(11, title="By name only", aircraft=[_aircraft("Viper")]),
        _rec(12, title="Someone else's",
             aircraft=[dict(_aircraft("Viper"), player_ucid="u-someone-else")]),
    ]
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        await _login(http)
        page = await http.get(f"{site_pages.REPLAYS_PATH}?mine=1")

    assert page.status_code == 200
    ids = {href.rsplit("/", 1)[-1] for href in _row_hrefs(page.text)}
    assert ids == {"10", "11"}, f"the mine filter returned {ids}"

    (statement, params) = [call for call in bus.apool.calls
                           if "FROM tacview_recordings r" in call[0]
                           and "ORDER BY" in call[0]][-1]
    assert "a.player_ucid = ANY(%(ucids)s::text[])" in statement
    assert "a.player_ucid IS NULL AND LOWER(a.pilot)" in statement
    assert params["ucids"] == ["u-root-1"]
    assert "viper" in params["pilots"]


@pytest.mark.asyncio
async def test_the_page_renders_in_the_readers_language(bus, config_dir):
    """The catalogue is the site's own: a German reader gets the German words."""
    from services.webservice import i18n

    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        http.cookies.set(i18n.COOKIE_NAME, "de")
        page = await http.get(site_pages.REPLAYS_PATH)
    assert page.status_code == 200
    assert "Aufzeichnungen" in page.text
    assert "Größe" in page.text or "Alle Aufzeichnungen" in page.text


def test_both_day_filters_read_the_moment_the_page_prints():
    """A filter on a day the list prints must narrow on that same day, never on the mission's clock."""
    terms, _ = site_reads._replay_terms(None, pilot=None, server=None,
                                        date_from=date(2024, 6, 1), date_to=date(2024, 6, 2),
                                        pilots=None, ucids=None)
    joined = " ".join(terms)
    assert site_reads.REPLAY_RECORDED_AT in joined
    assert "reference_time >=" not in joined and "reference_time <" not in joined


def test_the_list_orders_by_the_moment_the_recording_was_made():
    """Newest first means newest RECORDED, and the statement says so rather than trusting a double."""
    statement = site_reads._REPLAY_LIST_SQL.format(columns="r.id", scope="1 = 1", terms="",
                                                   recorded_at=site_reads.REPLAY_RECORDED_AT)
    assert "ORDER BY COALESCE(r.recording_time, r.reference_time) DESC, r.id DESC" in \
        " ".join(statement.split())
    assert "ORDER BY r.reference_time" not in statement


def test_the_library_scope_admits_a_recording_that_names_no_server():
    """An export directory several instances share cannot be attributed to one server: the service
    writes NULL there, and the page's library still lists the recording."""
    from services.webservice import site_reads

    assert "r.server_name = ANY(%(servers)s::text[])" in site_reads.REPLAY_SCOPE
    assert "r.server_name IS NULL" in site_reads.REPLAY_SCOPE
    # the server-scoped reads every other page uses stay an equality filter: only the replays differ
    assert "IS NULL" not in site_reads.SERVER_FILTER


def test_narrowing_by_server_never_matches_a_recording_that_names_no_server():
    """The server filter names one server; a recording that belongs to none must fall out of it."""
    from services.webservice import site_reads

    site = types.SimpleNamespace(servers=frozenset({"Legion"}))
    terms, params = site_reads._replay_terms(site, pilot=None, server="Legion", date_from=None,
                                             date_to=None, pilots=None)
    assert terms == ["AND r.server_name = %(server)s"]
    assert params["server"] == "Legion"


# --------------------------------------------------------------------------- the controls
#
# The list's controls are the site's own: a field and a button, never the top bar's magnifier box (a
# `.search` whose button carries no label, so a labelled submit inside it reads as stray text in a
# full-width box), and never a bare `input[type=date]`, which the page's CSS does not reach. A row
# carries its file's own download, so the whole recording is one click from the library.

@pytest.mark.asyncio
async def test_every_row_offers_the_whole_recordings_download(bus, config_dir):
    app, _ = build(config_dir)
    body = html.unescape((await _page(app, site_pages.REPLAYS_PATH)).text)
    rows = body.count('<a class="nm"')
    assert rows, "the list printed no recording to download"
    assert body.count('class="dl"') == rows, "a row without its file's download link"


@pytest.mark.asyncio
async def test_the_pilot_search_is_a_field_and_a_real_button(bus, config_dir):
    app, _ = build(config_dir)
    body = (await _page(app, site_pages.REPLAYS_PATH)).text
    assert '<input class="field" type="search"' in body, "the search box is not a field"
    assert 'class="btn btn-solid">Search' in body, "the search submit is not the site's button"
    assert '<div class="search">' not in body, "the top bar's magnifier box is being reused as a form"


@pytest.mark.asyncio
async def test_the_day_range_is_a_pair_of_fields_and_a_button(bus, config_dir):
    app, _ = build(config_dir)
    body = (await _page(app, site_pages.REPLAYS_PATH)).text
    assert body.count('<input class="field" type="date"') == 2, "a date input the page's CSS cannot reach"
    assert 'class="btn">Filter' in body, "the filter submit is not the site's button"
    assert 'class="tag">Filter' not in body, "the filter still wears the badge's chip"



# --------------------------------------------------------------------------- the shared directory
#
# A recording names a server only when exactly one instance owns its export directory. Two servers can
# share one `tacviewExportPath` (the extension allows both), and then every row is unattributed: a
# server filter that hides them all is worse than no filter, so the control is left out instead.

@pytest.mark.asyncio
async def test_a_shared_export_directory_leaves_the_server_filter_out(bus, config_dir):
    app, _ = build(config_dir)
    # copies: the fixture's rows are shared, and a mutation here would follow the next test
    bus.apool.recordings = [dict(row, server_name=None) for row in bus.apool.recordings]
    body = (await _page(app, site_pages.REPLAYS_PATH)).text
    assert 'class="tbl"' in body, "the recordings are still listed"
    assert ">All servers<" not in body, "a server filter nobody can narrow by"
    assert '{% trans %}Server{% endtrans %}' not in body


@pytest.mark.asyncio
async def test_an_attributed_directory_keeps_the_server_filter(bus, config_dir):
    app, _ = build(config_dir)
    body = (await _page(app, site_pages.REPLAYS_PATH)).text
    assert ">All servers<" in body and "Root-1" in body, "the filter is gone where it works"


# --------------------------------------------------------------- the total is its own statement

@pytest.mark.asyncio
async def test_the_list_carries_no_window_and_the_total_is_its_own_statement(bus, config_dir):
    """The page's rows and its total are TWO statements, and the list has no ``COUNT(*) OVER ()``.

    A window function makes the executor read EVERY filtered recording before the ``LIMIT`` can
    answer page 1 — measured at 5.5 s for a "my tacviews" page on a 60k-recording library, holding a
    pool connection for that whole time. The list must stop at its 25 rows; the total, which cannot,
    travels on its own.
    """
    app, _ = build(config_dir, door_config())
    async with asgi_client(app) as http:
        await _login(http)
        page = await http.get(f"{site_pages.REPLAYS_PATH}?q=viper")
    assert page.status_code == 200

    statements = [text for text, _params in bus.apool.calls]
    lists = [s for s in statements if "FROM tacview_recordings r" in s and "ORDER BY" in s]
    counts = [s for s in statements if "COUNT(*) AS total" in s]

    assert lists, "the page still runs its list statement"
    assert counts, "the total is answered by its own statement"
    assert not any("OVER (" in text for text in lists), \
        "the list must not read every row to fill one page"
    assert "OVER (" not in counts[0], "the total is a plain COUNT, not a window"
    # the total must count the SAME set the page shows: same filters, same site scope
    list_params = [p for s, p in bus.apool.calls
                   if "FROM tacview_recordings r" in s and "ORDER BY" in s][-1]
    count_params = [p for s, p in bus.apool.calls if "COUNT(*) AS total" in s][-1]
    assert count_params["pilot"] == list_params["pilot"] == "viper"
    assert count_params["servers"] == list_params["servers"], "one scope for both statements"

