"""Live PostgreSQL gate for the Tacview index store (``services.tacview.service.IndexStore``).

The store is SQL against the plugin's own tables; a stub store cannot tell whether psycopg has the
method being called or the statement is valid. This file runs the real store against a real server,
in a throwaway schema that is dropped afterwards. **Skipped when no PostgreSQL is configured**, so a
skip means the SQL was NOT exercised here, never that it passed.

    DCSSB_TEST_PG_URL=postgresql://user:pass@host:5432/dbname pytest tests/test_services_tacview_store_postgres.py

The schema is created for each test and dropped again; the database is otherwise untouched.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime
from typing import Any, Callable

import pytest

psycopg = pytest.importorskip("psycopg")
sqlparse = pytest.importorskip("sqlparse")

from pathlib import Path

from services.tacview.service import AircraftRow, IndexStore, RecordingRow, FileInfo

DSN = os.environ.get("DCSSB_TEST_PG_URL")
REPO = Path(__file__).resolve().parent.parent
TABLES = REPO / "plugins" / "tacview" / "db" / "tables.sql"

pytestmark = pytest.mark.skipif(
    not DSN, reason="no DCSSB_TEST_PG_URL set -- the store's SQL is not exercised live here")

#: the mission plugin's two carriers, shaped the way the resolution statement reads them
PLAYERS_DDL = """
CREATE TABLE players (ucid TEXT PRIMARY KEY, name TEXT, last_seen TIMESTAMP);
CREATE TABLE players_hist (ucid TEXT, name TEXT, time TIMESTAMP);
CREATE INDEX idx_players_hist_ucid_time ON players_hist (ucid, time);
"""


def recording(path: str = "Tacview-test.zip.acmi", server: str | None = "Legion",
              aircraft: int = 2, *, reference: datetime | None = None) -> RecordingRow:
    stamp = reference or datetime(2026, 6, 20, 0, 35, 3)
    return RecordingRow(
        file=FileInfo(path=path, size=46512, mtime=1781909244.16),
        title="Takeoff-Test",
        reference_time=stamp,
        recording_time=datetime(2026, 6, 19, 22, 35, 3),
        duration=742.13,
        data_source="DCS 2.9.27.25160",
        data_recorder="DCS2ACMI 1.9.6.105",
        aircraft=[AircraftRow(object_id=100 + index, type="F-16C_50", name="Viper", pilot=f"Pilot{index:02d}",
                              player_ucid=None, group="Blue", created_offset=0.0,
                              deleted_offset=742.13) for index in range(1, aircraft + 1)],
    )


def run(scenario: Callable[[Any], None], *, with_players: bool = True) -> None:
    """Run one scenario against a fresh schema, then drop it."""

    async def main() -> None:
        async with await psycopg.AsyncConnection.connect(DSN, autocommit=True) as conn:
            schema = f"tacview_store_{uuid.uuid4().hex[:10]}"
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            try:
                await conn.execute(f'SET search_path TO "{schema}"')
                for statement in sqlparse.split(TABLES.read_text(encoding="utf-8"), encoding="utf-8"):
                    if statement.strip():
                        await conn.execute(statement.strip())
                if with_players:
                    for statement in sqlparse.split(PLAYERS_DDL, encoding="utf-8"):
                        if statement.strip():
                            await conn.execute(statement.strip())
                await scenario(conn)
            finally:
                await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')

    asyncio.run(main())


def test_put_writes_the_recording_and_its_aircraft():
    """The insert of a recording and of every aircraft row: the statement psycopg refused."""
    async def scenario(conn):
        store = IndexStore(conn)
        await store.put("Legion", r"C:\Tacview", None, recording())
        known = await store.known("Legion", r"C:\Tacview")
        assert known == {"Tacview-test.zip.acmi": (46512, 1781909244.16)}
        rows = await (await conn.execute(
            "SELECT object_id, pilot, player_ucid FROM tacview_aircraft ORDER BY object_id")).fetchall()
        assert rows == [(101, "Pilot01", None), (102, "Pilot02", None)]

    run(scenario)


def test_a_shared_directory_writes_no_server_name():
    """A directory two instances share is not attributed: the column takes NULL."""
    async def scenario(conn):
        store = IndexStore(conn)
        await store.put("Legion", r"C:\Tacview", None, recording())
        assert await (await conn.execute("SELECT server_name FROM tacview_recordings")).fetchone() == (None,)

    run(scenario)


def test_put_again_replaces_the_aircraft_of_that_file():
    """A re-read file keeps one row and one set of aircraft, never a second copy."""
    async def scenario(conn):
        store = IndexStore(conn)
        await store.put("Legion", r"C:\Tacview", None, recording(aircraft=3))
        await store.put("Legion", r"C:\Tacview", None, recording(aircraft=2))
        assert await (await conn.execute("SELECT COUNT(*) FROM tacview_recordings")).fetchone() == (1,)
        assert await (await conn.execute("SELECT COUNT(*) FROM tacview_aircraft")).fetchone() == (2,)

    run(scenario)


def test_forget_removes_only_the_listed_files():
    async def scenario(conn):
        store = IndexStore(conn)
        await store.put("Legion", r"C:\Tacview", None, recording(path="a.zip.acmi"))
        await store.put("Legion", r"C:\Tacview", None, recording(path="b.zip.acmi"))
        await store.forget("Legion", r"C:\Tacview", ["a.zip.acmi"])
        assert await (await conn.execute("SELECT path FROM tacview_recordings")).fetchall() == \
            [("b.zip.acmi",)]

    run(scenario)


def test_resolve_reads_the_name_a_player_flew_under_at_that_moment():
    """players_hist holds the OLD name with the moment it ended; players the name in use."""
    async def scenario(conn):
        await conn.execute("INSERT INTO players VALUES ('u-new', 'NewName', TIMESTAMP '2026-07-01 00:00:00')")
        await conn.execute(
            "INSERT INTO players_hist VALUES ('u-new', 'OldName', TIMESTAMP '2026-06-20 00:35:03')")
        store = IndexStore(conn)
        mapping = await store.resolve(datetime(2026, 6, 20, 0, 35, 3), ["OldName", "NewName", "Nobody"])
        assert mapping == {"OldName": "u-new"}

    run(scenario)


def test_resolve_answers_nothing_without_the_player_tables():
    """A tacview-only installation has neither table: the pass still indexes."""
    async def scenario(conn):
        store = IndexStore(conn)
        assert await store.resolve(datetime(2026, 6, 20), ["Pilot01"]) == {}

    run(scenario, with_players=False)


def test_attach_fills_only_the_rows_that_carry_no_ucid():
    async def scenario(conn):
        store = IndexStore(conn)
        await store.put("Legion", r"C:\Tacview", None, recording(aircraft=2))
        await store.attach(1, {"Pilot01": "u-1"})
        await store.attach(1, {"Pilot01": "u-other", "Pilot02": "u-2"})
        rows = await (await conn.execute(
            "SELECT pilot, player_ucid FROM tacview_aircraft ORDER BY pilot")).fetchall()
        assert rows == [("Pilot01", "u-1"), ("Pilot02", "u-2")]

    run(scenario)


def test_unresolved_lists_the_recordings_whose_aircraft_have_no_ucid():
    async def scenario(conn):
        store = IndexStore(conn)
        await store.put("Legion", r"C:\Tacview", None, recording(aircraft=2))
        entries = await store.unresolved("Legion", r"C:\Tacview")
        assert [entry.names for entry in entries] == [["Pilot01", "Pilot02"]]
        await store.attach(1, {"Pilot01": "u-1", "Pilot02": "u-2"})
        assert await store.unresolved("Legion", r"C:\Tacview") == []

    run(scenario)


def test_the_ucid_column_probe_sees_the_migrated_column():
    async def scenario(conn):
        store = IndexStore(conn)
        assert await store.ucids_available() is True

    run(scenario)
