"""Live PostgreSQL gate for the userstats ``statistics`` / ``players`` foreign key.

``statistics.player_ucid`` references ``players(ucid)``. Both statements that write a hop (the
``registerDCSServer`` setup pass and a slot change) must create the player row themselves instead of
relying on another plugin's listener for the same event having committed first.

These pins need a real server: a stub cannot produce a foreign-key violation. **Skipped when no
PostgreSQL is configured**, so a skip means the SQL was NOT exercised here, never that it passed.

    DCSSB_TEST_PG_URL=postgresql://user:***@host:5432/dbname pytest tests/test_userstats_setup_database_fk.py

Every test builds a throwaway schema from the shipped DDL (``sql/tables.sql``, the mission plugin's
tables for ``players``/``missions``, the userstats tables) and drops it again.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, cast

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")

from psycopg import sql
from psycopg_pool import AsyncConnectionPool

from core import Server, Side
from plugins.userstats.listener import UserStatisticsEventListener

DSN: str = os.environ.get("DCSSB_TEST_PG_URL", "")
REPO = Path(__file__).resolve().parent.parent

#: the tables the two paths write into, in the order their foreign keys require
DDL_FILES = [
    REPO / "sql" / "tables.sql",
    REPO / "plugins" / "mission" / "db" / "tables.sql",
    REPO / "plugins" / "userstats" / "db" / "tables.sql",
]

#: the statement ``Player.prep`` runs (core/data/player.py), i.e. the mission plugin's side of the race
PREP_PLAYER = """
    INSERT INTO players (ucid, discord_id, name, last_seen)
    VALUES (%s, -1, %s, (now() AT TIME ZONE 'utc'))
    ON CONFLICT (ucid) DO UPDATE SET name=excluded.name, last_seen=excluded.last_seen
"""

SERVER = "Legion"
MISSION = "Caucasus"

pytestmark = pytest.mark.skipif(
    not DSN, reason="no DCSSB_TEST_PG_URL set -- the userstats SQL is not exercised live here")


class FakePlayer:
    """A roster entry: attribute reads where a ``Player`` is expected, item reads where an event dict is."""

    def __init__(self, id: int, ucid: str, name: str, unit_type: str = "F-16C_50",
                 unit_callsign: str = "Viper11", side: Side = Side.BLUE, sub_slot: int = 0):
        self.id = id
        self.ucid = ucid
        self.name = name
        self.unit_type = unit_type
        self.unit_callsign = unit_callsign
        self.side = side
        self.sub_slot = sub_slot

    def __getitem__(self, key: str):
        return getattr(self, key)


class FakeServer:
    """``_setup_database`` and ``onPlayerChangeSlot`` read ``name``, ``mission_id`` and the roster."""

    def __init__(self, players: list[FakePlayer], mission_id: int = -1, name: str = SERVER):
        self.name = name
        self.mission_id = mission_id
        self._players = players

    def get_active_players(self) -> list[FakePlayer]:
        return list(self._players)

    def get_player(self, id: int) -> FakePlayer | None:
        return next((player for player in self._players if player.id == id), None)


def listener_stub(pool: AsyncConnectionPool,
                  cls: type[UserStatisticsEventListener] = UserStatisticsEventListener):
    """The listener with just the plugin attributes it reads off its owner."""
    plugin: Any = SimpleNamespace(
        bot=SimpleNamespace(bus=None), node=SimpleNamespace(config={}), pool=None, apool=pool,
        locals={}, loop=None, get_config=lambda *args, **kwargs: {})
    return cls(plugin)


def event_data(player: FakePlayer, side: int = 2) -> dict:
    return {"id": player.id, "side": side, "unit_type": player.unit_type,
            "unit_callsign": player.unit_callsign, "sub_slot": player.sub_slot}


async def change_slot(listener: UserStatisticsEventListener, server: Server, player: FakePlayer,
                      side: int = 2) -> None:
    """Dispatch the handler as the bus does, letting its exceptions reach the caller."""
    await listener.__events__["onPlayerChangeSlot"](listener, server, event_data(player, side))


def setup_data(mission: str = MISSION) -> dict:
    return {"current_mission": mission, "current_map": mission, "channel": f"sync-{SERVER.lower()}"}


async def open_mission(conn, mission: str = MISSION) -> int:
    await conn.execute("INSERT INTO servers (server_name) VALUES (%s) ON CONFLICT DO NOTHING", (SERVER,))
    cursor = await conn.execute(
        "INSERT INTO missions (server_name, mission_name, mission_theatre) VALUES (%s, %s, %s) RETURNING id",
        (SERVER, mission, mission))
    return (await cursor.fetchone())[0]


async def count(conn, table: str, ucid: str) -> int:
    column = "player_ucid" if table == "statistics" else "ucid"
    query = sql.SQL("SELECT COUNT(*) FROM {table} WHERE {column} = %s").format(
        table=sql.Identifier(table), column=sql.Identifier(column))
    cursor = await conn.execute(query, (ucid,))
    return (await cursor.fetchone())[0]


async def player_name(conn, ucid: str) -> str:
    cursor = await conn.execute("SELECT name FROM players WHERE ucid = %s", (ucid,))
    return (await cursor.fetchone())[0]


def run(scenario: Callable[[object, AsyncConnectionPool], Awaitable[None]]) -> None:
    """Run one scenario against a fresh schema, then drop it."""

    async def main() -> None:
        schema = f"userstats_fk_{uuid.uuid4().hex[:10]}"
        async with await psycopg.AsyncConnection.connect(DSN, autocommit=True) as admin:
            await admin.execute(f'CREATE SCHEMA "{schema}"')
            try:
                await admin.execute(f'SET search_path TO "{schema}"')
                for path in DDL_FILES:
                    await admin.execute(path.read_text(encoding="utf-8"))

                async def configure(conn):
                    await conn.execute(f'SET search_path TO "{schema}"')
                    await conn.commit()

                pool = AsyncConnectionPool(DSN, min_size=2, max_size=4, open=False,
                                           configure=configure, name="userstats-fk")
                await pool.open()
                try:
                    await scenario(admin, pool)
                finally:
                    await pool.close()
            finally:
                await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')

    asyncio.run(main())


def test_setup_database_creates_the_player_row_while_the_mission_handler_prepares_it():
    """The setup pass runs as its own task inside the register batch: a missing row is not a violation."""
    async def scenario(conn, pool):
        mission_id = await open_mission(conn)
        player = FakePlayer(2, "u-new", "NewPilot")
        server = cast(Server, FakeServer([player], mission_id))
        listener = listener_stub(pool)

        async def mission_side_prep():
            # the mission listener's prep commits after the setup pass has started writing
            await asyncio.sleep(0.2)
            async with pool.connection() as prep_conn:
                await prep_conn.execute(PREP_PLAYER, (player.ucid, player.name))

        results = await asyncio.gather(listener._setup_database(server, setup_data()),
                                       mission_side_prep(), return_exceptions=True)
        failures = [result for result in results if isinstance(result, BaseException)]
        assert failures == []
        assert await count(conn, "players", player.ucid) == 1
        cursor = await conn.execute(
            "SELECT mission_id, slot, side, hop_off FROM statistics WHERE player_ucid = %s", (player.ucid,))
        assert await cursor.fetchall() == [(mission_id, player.unit_type, int(player.side.value), None)]

    run(scenario)


def test_setup_database_refreshes_the_name_of_an_existing_player():
    """A player row that already exists is updated in place, never duplicated."""
    async def scenario(conn, pool):
        mission_id = await open_mission(conn)
        await conn.execute("INSERT INTO players (ucid, discord_id, name, last_seen) "
                           "VALUES ('u-old', -1, 'OldName', (now() AT TIME ZONE 'utc'))")
        player = FakePlayer(2, "u-old", "NewPilot")
        server = cast(Server, FakeServer([player], mission_id))
        await listener_stub(pool)._setup_database(server, setup_data())
        assert await count(conn, "players", player.ucid) == 1
        assert await player_name(conn, player.ucid) == "NewPilot"

    run(scenario)


def test_setup_database_rebinds_a_missing_name_as_an_empty_string():
    """A player object without a name binds '' so the NOT NULL-free upsert still writes a row."""
    async def scenario(conn, pool):
        mission_id = await open_mission(conn)
        player = FakePlayer(2, "u-noname", None)
        server = cast(Server, FakeServer([player], mission_id))
        await listener_stub(pool)._setup_database(server, setup_data())
        assert await player_name(conn, player.ucid) == ""

    run(scenario)


def test_a_slot_change_of_a_roster_player_without_a_row_creates_it_once():
    """``/delete-player`` can remove the row under a flying player: the next hop recreates it."""
    async def scenario(conn, pool):
        mission_id = await open_mission(conn)
        player = FakePlayer(2, "u-flown", "Flying")
        await conn.execute(PREP_PLAYER, (player.ucid, player.name))
        await conn.execute("DELETE FROM players WHERE ucid = %s", (player.ucid,))
        server = cast(Server, FakeServer([player], mission_id))
        listener = listener_stub(pool)

        await change_slot(listener, server, player)
        assert await count(conn, "players", player.ucid) == 1
        assert await count(conn, "statistics", player.ucid) == 1

        await change_slot(listener, server, player)
        assert await count(conn, "players", player.ucid) == 1
        assert await count(conn, "statistics", player.ucid) == 2

    run(scenario)


def test_a_slot_change_without_a_mission_writes_nothing():
    """``mission_id == -1`` means no mission is open: there is no hop to attribute."""
    async def scenario(conn, pool):
        player = FakePlayer(2, "u-nomission", "Flying")
        server = cast(Server, FakeServer([player], -1))
        await change_slot(listener_stub(pool), server, player)
        assert await count(conn, "players", player.ucid) == 0
        assert await count(conn, "statistics", player.ucid) == 0

    run(scenario)
