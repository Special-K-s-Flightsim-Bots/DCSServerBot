"""The replay checkpoints: the pass that writes them, the switch that turns them off, and the SQL.

The writer is the index pass itself — it already accumulates the object state of every frame, and a
checkpoint is that state packed at an interval boundary. Pinned here:

* the interval and the offsets the file actually carries, and that a second pass over an unchanged
  file writes nothing (row count and ``indexed_at`` unchanged);
* that the checkpoint set is a function of the recording row, so a re-put replaces it, a deleted
  recording takes its checkpoints with it, and a renamed sortie leaves one set on the surviving id;
* that ``index.checkpoint_minutes: 0`` writes no row and issues no checkpoint statement, and that a
  value the schema refuses is refused at load, naming the key.

The store pins run against a REAL PostgreSQL when ``DCSSB_TEST_PG_URL`` is set, in a throwaway
schema that is dropped afterwards: a stub store cannot fail a constraint, and the shape of the
table is the point of this file. Without the variable they SKIP — a skip means the DDL was NOT
executed here, never that it passed.

    DCSSB_TEST_PG_URL=postgresql://user:***@host:5432/dbname pytest -q -n 0 \
        tests/test_services_tacview_checkpoints.py
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import types
import uuid

from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Mapping, Sequence

import pytest

sqlparse = pytest.importorskip("sqlparse")
psycopg = pytest.importorskip("psycopg")

from core.tacview import checkpoint
from services.tacview import service as tacview_service
from services.tacview.service import (
    AircraftRow,
    CheckpointRow,
    FileInfo,
    IndexStore,
    RecordingRow,
    Root,
    fingerprint_file,
    list_directory,
    read_recording,
    roots,
    sync,
)

REPO = Path(__file__).resolve().parent.parent
DB = REPO / "plugins" / "tacview" / "db"
TABLES = DB / "tables.sql"
MIGRATION_3_0 = DB / "update_v3.0.sql"
MIGRATION_3_1 = DB / "update_v3.1.sql"

PREAMBLE = """\
FileType=text/acmi/tacview
FileVersion=2.2
0,ReferenceTime=2026-12-01T19:00:00Z
0,RecordingTime=2026-12-01T19:00:05Z
0,Title=Checkpoint fixture
"""

#: Frames at 0, 100, 300.5, 599, 600 and 900 s: the boundaries of a five minute interval are crossed
#: at 300.5, 600 and 900, and each of those offsets is the one the FILE carries.
BODY = """\
#0
1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Pilot01,Group=Red
2,Type=Ground+Structure,Name=Building
#100
1,T=1|2
#300.5
1,T=3|4
#599
1,T=5|6
#600
1,T=7|8
#900
1,T=9|10
"""

#: The marker, the offset and the state a five minute interval produces from :data:`BODY`.
BOUNDARIES = [(300.5, "#300.5"), (600.0, "#600"), (900.0, "#900")]


def write_acmi(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (PREAMBLE + BODY).replace("\n", "\r\n")
    path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
    return str(path)


def one_recording(tmp_path: Path, name: str = "one.acmi") -> tuple[Path, FileInfo]:
    root = tmp_path / "Tacview"
    write_acmi(root / name)
    info = [entry for entry in list_directory(root) if entry.path == name][0]
    return root, info


class PassStore:
    """An in-memory ``Store``: the recording rows, their checkpoints, and one write per path.

    ``indexed_at`` stands in for the row's stored timestamp: a pass that writes a row bumps it, so a
    pass that changed nothing is visible as an unchanged stamp.
    """

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], RecordingRow] = {}
        self.checkpoints: dict[tuple[str, str, str], list[CheckpointRow]] = {}
        self.writes: list[str] = []
        self.indexed_at: dict[str, int] = {}
        self.removals: list[str] = []

    def _key(self, node_name: str, root: str, path: str) -> tuple[str, str, str]:
        return node_name, root, path

    async def known(self, node_name: str, root: str) -> dict[str, tuple[int, float]]:
        return {key[2]: (row.file.size, row.file.mtime)
                for key, row in self.rows.items() if key[0] == node_name and key[1] == root}

    async def put(self, node_name: str, root: str, server_name: str | None,
                  row: RecordingRow, aliases: Sequence[str] = ()) -> None:
        key = self._key(node_name, root, row.file.path)
        for alias in aliases:
            stale = self._key(node_name, root, alias)
            self.rows.pop(stale, None)
            self.checkpoints.pop(stale, None)
            self.indexed_at.pop(alias, None)
        self.rows[key] = row
        self.checkpoints[key] = list(row.checkpoints)
        self.writes.append(row.file.path)
        self.indexed_at[row.file.path] = self.indexed_at.get(row.file.path, 0) + 1

    async def attribute(self, node_name: str, root: str, server_name: str | None) -> None:
        return None

    async def forget(self, node_name: str, root: str, paths: Sequence[str]) -> None:
        for path in paths:
            key = self._key(node_name, root, path)
            self.rows.pop(key, None)
            self.checkpoints.pop(key, None)
            self.indexed_at.pop(path, None)
            self.removals.append(path)

    async def ucids_available(self) -> bool:
        return False

    async def resolve(self, at: datetime, names: Sequence[str]) -> dict[str, str]:
        return {}

    async def unresolved(self, node_name: str, root: str,
                         skip: Sequence[str] = ()) -> list:
        return []

    async def attach(self, recording_id: int, ucids: Mapping[str, str]) -> None:
        return None

    def stored(self, root: str, path: str, node_name: str = "node-1") -> list[CheckpointRow]:
        return self.checkpoints.get(self._key(node_name, root, path), [])


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 1. The writer: one checkpoint per boundary, at the offsets the file carries


def test_a_pass_writes_one_checkpoint_per_boundary_at_the_files_own_offsets(tmp_path):
    root, info = one_recording(tmp_path)

    row = read_recording(info, root, checkpoint_minutes=5)

    assert [(checkpoint_row.offset_seconds, checkpoint_row.marker)
            for checkpoint_row in row.checkpoints] == BOUNDARIES
    assert row.duration == 900.0, "the pass still reports the file's frame span"


def test_each_stored_checkpoint_unpacks_to_the_state_of_that_frame(tmp_path):
    """The payload is a ``Seed``: the offset, the marker as the file carries it, and the state."""
    root, info = one_recording(tmp_path)

    row = read_recording(info, root, checkpoint_minutes=5)

    for stored, (offset, marker) in zip(row.checkpoints, BOUNDARIES):
        seed = checkpoint.unpack(stored.state)
        assert seed.offset == offset
        assert seed.marker == marker.encode("utf-8")
        assert seed.file_type == "text/acmi/tacview"
        assert seed.file_version == "2.2"
        assert seed.reference_time == datetime(2026, 12, 1, 19, 0, 0)
        # the state is the one BEFORE the frame the marker names, so the T of that frame is absent
        assert "T" in seed.state[1]
        # object 0 is the preamble, always present
        assert 0 in seed.state and 2 in seed.state


def test_the_state_a_checkpoint_carries_is_the_one_before_its_own_frame(tmp_path):
    """A checkpoint is the state BEFORE the frame its marker names: at 300.5 ``T`` is still ``1|2``,
    and the frame at 599 has already been applied by the time the 600 boundary is taken."""
    root, info = one_recording(tmp_path)

    row = read_recording(info, root, checkpoint_minutes=5)

    first, second = row.checkpoints[0], row.checkpoints[1]
    assert checkpoint.unpack(first.state).state[1]["T"] == "1|2"
    assert checkpoint.unpack(second.state).state[1]["T"] == "5|6"


def test_a_checkpoint_holds_the_file_it_is_valid_for(tmp_path):
    root, info = one_recording(tmp_path)
    path = root / info.path

    row = read_recording(info, root, checkpoint_minutes=5)

    expected = hashlib.sha1(path.read_bytes()[:4096]).hexdigest()
    assert fingerprint_file(path) == expected
    for stored in row.checkpoints:
        assert stored.source_size == info.size == path.stat().st_size
        assert stored.source_fingerprint == expected


def test_a_second_pass_over_the_same_file_writes_no_row_and_moves_no_timestamp(tmp_path):
    root, info = one_recording(tmp_path)
    store = PassStore()
    read = partial(read_recording, checkpoint_minutes=5)

    first = asyncio.run(sync(store, str(root), node_name="node-1", server_name="Server One",
                             read=read))
    stored = store.stored(os.path.abspath(str(root)), "one.acmi")
    assert first.written == 1 and len(stored) == 3
    stamp = store.indexed_at["one.acmi"]
    store.writes.clear()

    second = asyncio.run(sync(store, str(root), node_name="node-1", server_name="Server One",
                              read=read))

    assert second.written == 0 and second.scanned == 1
    assert store.writes == [], "an unchanged file was written again"
    assert store.indexed_at["one.acmi"] == stamp, "the row's indexed_at moved"
    assert len(store.stored(os.path.abspath(str(root)), "one.acmi")) == 3


def test_a_changed_file_replaces_its_whole_checkpoint_set(tmp_path):
    """A re-read file is a re-derived set: the delete and the insert travel with its row."""
    root, info = one_recording(tmp_path)
    store = PassStore()
    read = partial(read_recording, checkpoint_minutes=5)
    asyncio.run(sync(store, str(root), node_name="node-1", server_name="Server One", read=read))

    # the recording grew a later boundary and was re-indexed
    grown = BODY + "#1200\n1,T=11|12\n"
    target = root / "one.acmi"
    target.write_bytes(b"\xef\xbb\xbf" + (PREAMBLE + grown).replace("\n", "\r\n").encode("utf-8"))
    bigger = [entry for entry in list_directory(root) if entry.path == "one.acmi"][0]
    asyncio.run(sync(store, str(root), node_name="node-1", server_name="Server One", read=read))

    stored = store.stored(os.path.abspath(str(root)), "one.acmi")
    assert [row.offset_seconds for row in stored] == [300.5, 600.0, 900.0, 1200.0]
    assert {row.source_size for row in stored} == {bigger.size}
    assert bigger.size > info.size, "the fixture did not actually change"


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 2. The switch


def test_zero_minutes_records_nothing_on_the_row(tmp_path):
    root, info = one_recording(tmp_path)

    assert read_recording(info, root, checkpoint_minutes=0).checkpoints == []


def test_zero_minutes_writes_no_row_and_issues_no_checkpoint_statement(tmp_path):
    root, info = one_recording(tmp_path)
    conn = FakeConnection()

    async def scenario() -> None:
        row = read_recording(info, root, checkpoint_minutes=0)
        await IndexStore(conn).put("node-1", os.path.abspath(str(root)), "Server One", row)

    asyncio.run(scenario())

    assert not [text for text, _ in conn.calls if "tacview_checkpoints" in text], \
        "a disabled instance issued a checkpoint statement"
    assert not [sql for sql, _ in conn.many if "tacview_checkpoints" in sql], \
        "a disabled instance wrote a checkpoint row"
    assert [sql for sql, _ in conn.many if "INSERT INTO tacview_aircraft" in sql], \
        "control: the aircraft rows of the same put were written"


def test_a_missing_checkpoint_table_records_nothing_and_never_fails_the_pass(tmp_path):
    """An install that has not migrated: the pass writes its recording and skips the checkpoints.

    The service does not start a pass before the plugin's migration has committed, so this answers
    the table dropped underneath a running pass: silent, and never a raised statement.
    """
    root, info = one_recording(tmp_path)
    conn = FakeConnection(tables=False)

    async def scenario() -> None:
        store = IndexStore(conn)
        row = read_recording(info, root, checkpoint_minutes=5)
        await store.put("node-1", os.path.abspath(str(root)), "Server One", row)
        # a second row in the same pass asks the probe no second time
        await store.put("node-1", os.path.abspath(str(root)), "Server One", row)

    asyncio.run(scenario())

    probes = [text for text, _ in conn.calls if text == "SELECT to_regclass('tacview_checkpoints')"]
    assert len(probes) == 1, "the table was probed once per row, not once per store"
    assert not [text for text in conn.many if "tacview_checkpoints" in text]
    assert any("INSERT INTO tacview_recordings AS r" in text for text, _ in conn.calls), \
        "a missing checkpoint table failed the recording row too"


def test_the_interval_is_read_from_the_instances_index_block(tmp_path):
    settings = {"index": {"minutes": 5}}
    assert tacview_service._checkpoint_minutes(settings) == \
        tacview_service.DEFAULT_CHECKPOINT_MINUTES
    assert tacview_service._checkpoint_minutes({"index": {"checkpoint_minutes": 0}}) == 0
    assert tacview_service._checkpoint_minutes({"index": {"checkpoint_minutes": 15}}) == 15
    # a value the schema refuses still loads here: read as the default rather than as an interval
    assert tacview_service._checkpoint_minutes({"index": {"checkpoint_minutes": "x"}}) == \
        tacview_service.DEFAULT_CHECKPOINT_MINUTES


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 3. The switch reaches the root, and a shared directory keeps the longest interval


def _instance(name: str, server: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(server_name=server, locals={})


def _config(tmp_path: Path, **index: Any) -> dict:
    return {"DEFAULT": {"index": dict(index)}}


def test_a_root_carries_the_checkpoint_interval_of_its_instance(tmp_path):
    config = {"DEFAULT": {"index": {"minutes": 5, "checkpoint_minutes": 0}}}
    instances = {"DCS.one": _instance("one", "Server One")}

    configured = roots(config, "node-1", {"extensions": {"Tacview": {
        "tacviewExportPath": str(tmp_path / "Tacview")}}}, instances)

    assert configured == [Root(path=str(tmp_path / "Tacview"), server_name="Server One",
                               minutes=5, checkpoint_minutes=0)]


def test_a_shared_root_keeps_the_longest_checkpoint_interval(tmp_path):
    """One directory is one set of rows: an instance that disabled checkpoints must not decide it."""
    shared = str(tmp_path / "Tacview")
    config = {"node-1": {"DCS.on": {"index": {"minutes": 5, "checkpoint_minutes": 15}},
                         "DCS.off": {"index": {"minutes": 10, "checkpoint_minutes": 0}}}}
    instances = {"DCS.on": _instance("on", "Server One"), "DCS.off": _instance("off", "Server Two")}
    node_locals = {"extensions": {"Tacview": {"tacviewExportPath": shared}}}

    configured = roots(config, "node-1", node_locals, instances)

    assert len(configured) == 1
    assert configured[0].minutes == 5, "the shortest scan interval still wins"
    assert configured[0].checkpoint_minutes == 15


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 4. The schema documents the key, refuses a negative one, and names it


SCHEMA_DIR = REPO / "services" / "tacview" / "schemas"
SERVICE_SCHEMA = SCHEMA_DIR / "tacview_schema.yaml"


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    """The validator resolves nodes.yaml/servers.yaml through ``COMMAND_LINE_ARGS.config``."""
    directory = tmp_path / "config"
    directory.mkdir()
    (directory / "servers.yaml").write_text("{}\n", encoding="utf-8")
    (directory / "nodes.yaml").write_text(
        "pytest:\n"
        "  public_ip: 127.0.0.1\n"
        "  instances:\n"
        "    DCS.dcs_serverrelease:\n"
        "      home: /home/dcs\n",
        encoding="utf-8")
    import core.commandline as commandline
    from core.utils import validators

    saved_instance = validators.NodeData._instance
    argv = types.SimpleNamespace(config=str(directory), node="pytest")
    monkeypatch.setattr(commandline, "COMMAND_LINE_ARGS", argv, raising=False)
    monkeypatch.setattr(validators, "COMMAND_LINE_ARGS", argv, raising=False)
    validators.NodeData._instance = None
    yield directory
    validators.NodeData._instance = saved_instance


def test_the_schema_accepts_zero_and_the_default_interval(config_dir):
    from core.utils.configwrite import validate_against_schema

    for value in (0, 5, 15):
        validate_against_schema(f"DEFAULT:\n  index:\n    checkpoint_minutes: {value}\n",
                                [str(SERVICE_SCHEMA)],
                                path=config_dir / "services" / "tacview.yaml")


def test_a_negative_interval_is_refused_at_load_naming_the_key(config_dir):
    from core.utils.configwrite import ConfigValidationError, validate_against_schema

    with pytest.raises(ConfigValidationError) as refusal:
        validate_against_schema("DEFAULT:\n  index:\n    checkpoint_minutes: -1\n",
                                [str(SERVICE_SCHEMA)],
                                path=config_dir / "services" / "tacview.yaml")
    said = f"{refusal.value.error_path}{refusal.value.errors}{refusal.value}"
    assert "checkpoint_minutes" in said


def test_the_description_is_the_only_config_reference():
    """The ``desc:`` in the schema is the doc page: one place, no second prose about the key."""
    text = SERVICE_SCHEMA.read_text(encoding="utf-8")
    assert "checkpoint_minutes:" in text
    assert "0 stores none." in text


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 5. The SQL against a REAL PostgreSQL: a stub store cannot fail a constraint


DSN = os.environ.get("DCSSB_TEST_PG_URL")

live = pytest.mark.skipif(
    not DSN, reason="no DCSSB_TEST_PG_URL set -- the checkpoint DDL is not exercised live here")


def sql_statements(path: Path) -> list[str]:
    """Every statement of a file, comments stripped — prose mentioning a table is not a statement."""
    text = sqlparse.format(path.read_text(encoding="utf-8"), strip_comments=True)
    return [statement.strip() for statement in sqlparse.split(text, encoding="utf-8")
            if statement.strip()]


def recording(path: str, *, size: int, checkpoints: Sequence[CheckpointRow] = ()) -> RecordingRow:
    return RecordingRow(
        file=FileInfo(path=path, size=size, mtime=1781909244.16),
        title="Takeoff-Test", reference_time=datetime(2026, 12, 1, 19, 0, 0),
        recording_time=datetime(2026, 12, 1, 19, 0, 5), duration=900.0,
        data_source="DCS", data_recorder="DCS2ACMI",
        aircraft=[AircraftRow(object_id=1, type="F-16C_50", name="Viper", pilot="Pilot01",
                              group="Blue", created_offset=0.0, deleted_offset=900.0)],
        checkpoints=list(checkpoints))


def checkpoints(count: int, *, size: int = 46512) -> list[CheckpointRow]:
    return [CheckpointRow(offset_seconds=300.0 * index,
                          marker=f"#{300 * index:g}",
                          state=checkpoint.pack({0: {"Title": "Takeoff-Test"}}, 300.0 * index,
                                                f"#{300 * index:g}", "text/acmi/tacview", "2.2",
                                                datetime(2026, 12, 1, 19, 0, 0)),
                          source_size=size, source_fingerprint="0" * 40)
            for index in range(1, count + 1)]


def run_live(scenario, *, ddls=(TABLES,), rerun=MIGRATION_3_1) -> None:
    """Run one scenario in a schema of its own, then drop it.

    *ddls* is the file set that builds the schema; *rerun* is a migration that is executed a second
    time afterwards, because the loader re-runs a file whose version was never stored.
    """

    async def main() -> None:
        async with await psycopg.AsyncConnection.connect(DSN, autocommit=True) as conn:
            schema = f"tacview_cp_{uuid.uuid4().hex[:10]}"
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            try:
                await conn.execute(f'SET search_path TO "{schema}"')
                for path in ddls:
                    for statement in sql_statements(path):
                        await conn.execute(statement)
                if rerun is not None:
                    for statement in sql_statements(rerun):
                        await conn.execute(statement)
                await scenario(conn)
            finally:
                await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')

    asyncio.run(main())


async def count(conn, sql: str) -> Any:
    return (await (await conn.execute(sql)).fetchone())[0]


@live
def test_the_migration_lands_on_the_same_shape_as_a_fresh_install():
    """``update_v3.0`` + ``update_v3.1`` on a 3.0 install, and ``tables.sql`` on a fresh one: the
    checkpoint table must be the same table, column for column."""
    shapes: list[list[tuple]] = []

    async def shape(conn) -> None:
        cursor = await conn.execute("""
            SELECT column_name, data_type, is_nullable, character_maximum_length
              FROM information_schema.columns
             WHERE table_name = 'tacview_checkpoints'
             ORDER BY ordinal_position
        """)
        columns = list(await cursor.fetchall())
        cursor = await conn.execute("""
            SELECT kcu.column_name, tc.constraint_type, rc.delete_rule
              FROM information_schema.table_constraints tc
              JOIN information_schema.key_column_usage kcu ON kcu.constraint_name = tc.constraint_name
              LEFT JOIN information_schema.referential_constraints rc
                     ON rc.constraint_name = tc.constraint_name
             WHERE tc.table_name = 'tacview_checkpoints'
             ORDER BY tc.constraint_type, kcu.ordinal_position
        """)
        shapes.append(columns + list(await cursor.fetchall()))

    run_live(lambda conn: shape(conn), ddls=(MIGRATION_3_0, MIGRATION_3_1))
    run_live(lambda conn: shape(conn))

    assert len(shapes) == 2 and shapes[0] == shapes[1], shapes
    named = {column[0] for column in shapes[1] if len(column) == 4}
    assert named == {"recording_id", "offset_seconds", "marker", "state", "source_size",
                     "source_fingerprint"}, named


@live
def test_a_put_writes_the_set_a_re_put_replaces_it_and_a_delete_cascades():
    """Insert, re-put replaces (count and ``source_size`` move), and the cascade removes the rows."""

    async def scenario(conn) -> None:
        store = IndexStore(conn)
        root = r"C:\Tacview"
        await store.put("Legion", root, None, recording("a.acmi", size=46512,
                                                        checkpoints=checkpoints(3)))
        print("after insert:", await count(conn, "SELECT COUNT(*) FROM tacview_checkpoints"))
        assert await count(conn, "SELECT COUNT(*) FROM tacview_checkpoints") == 3
        assert await count(conn, "SELECT DISTINCT source_size FROM tacview_checkpoints") == 46512

        await store.put("Legion", root, None, recording("a.acmi", size=90000,
                                                        checkpoints=checkpoints(5, size=90000)))
        print("after re-put:", await count(conn, "SELECT COUNT(*) FROM tacview_checkpoints"))
        assert await count(conn, "SELECT COUNT(*) FROM tacview_checkpoints") == 5
        assert await count(conn, "SELECT DISTINCT source_size FROM tacview_checkpoints") == 90000

        # the payload survives the round trip through BYTEA
        blob = await count(conn, "SELECT state FROM tacview_checkpoints ORDER BY offset_seconds")
        assert checkpoint.unpack(blob).offset == 300.0

        await conn.execute("DELETE FROM tacview_recordings")
        print("after delete :", await count(conn, "SELECT COUNT(*) FROM tacview_checkpoints"))
        assert await count(conn, "SELECT COUNT(*) FROM tacview_checkpoints") == 0

    run_live(scenario)


@live
def test_a_renamed_sortie_leaves_one_checkpoint_set_on_the_surviving_id():
    """Two members of one sortie were indexed: the oldest id survives, and only it keeps rows."""

    async def scenario(conn) -> None:
        store = IndexStore(conn)
        root = r"C:\Tacview"
        await store.put("Legion", root, None,
                        recording("a.zip.acmi", size=46512, checkpoints=checkpoints(3)))
        await store.put("Legion", root, None,
                        recording("a.txt.acmi", size=90000, checkpoints=checkpoints(2, size=90000)),
                        aliases=["a.zip.acmi"])
        ids = await (await conn.execute(
            "SELECT id, path FROM tacview_recordings ORDER BY id")).fetchall()
        stored = await (await conn.execute(
            "SELECT recording_id, COUNT(*) FROM tacview_checkpoints GROUP BY 1")).fetchall()
        print("recordings:", ids, "checkpoint sets:", stored)
        assert len(ids) == 1 and ids[0][1] == "a.txt.acmi"
        assert stored == [(ids[0][0], 2)]

    run_live(scenario)


@live
def test_a_row_without_checkpoints_writes_none_and_leaves_a_stored_set_alone():
    """``checkpoint_minutes: 0`` (and an install that never migrated) writes no row; the delete and
    the insert are the only statements the store sends for it, and neither runs."""

    async def scenario(conn) -> None:
        store = IndexStore(conn)
        root = r"C:\Tacview"
        await store.put("Legion", root, None,
                        recording("a.acmi", size=46512, checkpoints=checkpoints(3)))
        await store.put("Legion", root, None, recording("a.acmi", size=46512))
        assert await count(conn, "SELECT COUNT(*) FROM tacview_checkpoints") == 3, \
            "a re-read with the feature off is not a reason to read this table"
        await store.put("Legion", root, None, recording("b.acmi", size=46512))
        assert await count(conn, "SELECT COUNT(*) FROM tacview_recordings") == 2
        await conn.execute("DELETE FROM tacview_recordings")
        assert await count(conn, "SELECT COUNT(*) FROM tacview_checkpoints") == 0

    run_live(scenario)


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# The store's calls, recorded (a stub, used only where the live pins above cannot assert a NEGATIVE)


class FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    async def fetchall(self):
        return self._rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConnection:
    """Records the SQL the store sends; answers the probes and the returns it expects."""

    def __init__(self, recording_id: int = 7, tables: bool = True):
        self.recording_id = recording_id
        #: what ``to_regclass`` answers: both plugin tables, or the checkpoint table's absence
        self.tables = tables
        self.calls: list[tuple[str, Any]] = []
        self.many: list[tuple[str, list]] = []

    async def commit(self) -> None:
        return None

    async def execute(self, sql, params=None):
        text = " ".join(sql.split())
        self.calls.append((text, params))
        if text.startswith("SELECT to_regclass('tacview_checkpoints')"):
            return FakeCursor([("tacview_checkpoints",) if self.tables else (None,)])
        if text.startswith("SELECT to_regclass"):
            return FakeCursor([("tacview_recordings",), ("tacview_aircraft",)])
        if text.endswith("RETURNING id"):
            return FakeCursor([(self.recording_id,)])
        return FakeCursor([])

    async def executemany(self, sql, params):
        self.many.append((" ".join(sql.split()), list(params)))
        return FakeCursor([])

    def cursor(self):
        return _FakeCursorContext(self)


class _FakeCursorContext:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc_info):
        return False
