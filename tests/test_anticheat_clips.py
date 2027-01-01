"""Pins for the confirmed finding's Tacview clip: matching, window, trim and storage.

The ACMI fixture is a tiny real recording written by the test and read back through
``core.tacview.acmi.scan``; the node is a fake holder over those bytes. No PostgreSQL is reached.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import types
from datetime import datetime, timedelta

import pytest

from core import UploadStatus
from core.tacview import scan
from core.tacview.checkpoint import pack
from plugins.anticheat import clips

NOW = datetime(2026, 12, 27, 20, 0, 0)
ROOT = "/export"
SERVER = "Gotland"
HOME = "/srv/inst"
def _acmi_bytes(created: float = 20.0, deleted: float = 80.0) -> bytes:
    return (
        "FileType=text/acmi/tacview\n"
        "FileVersion=2.2\n"
        "0,ReferenceTime=2026-12-27T19:59:00Z\n"
        "#0\n"
        "3,Type=Ground+Structure,Name=Building\n"
        f"#{created:g}\n"
        "1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Falcon-7,Group=Blue\n"
        f"#{deleted:g}\n"
        "-1\n"
        "#100\n"
        "3,T=1|2|3\n"
    ).encode("utf-8")


ACMI = _acmi_bytes()


class FakeCursor:
    def __init__(self, store: "FakeStore"):
        self.store = store
        self._rows: list[dict] = []
        self._one: dict | None = None
        self._select = False
        self.rowcount = 0

    async def execute(self, sql, params=None):
        statement = " ".join(str(sql).split())
        params = tuple(params or ())
        self._rows = []
        self._one = None
        self.rowcount = 0
        self._select = statement.upper().startswith("SELECT")
        if self._select:
            self._rows = self.store.read(statement, params)
            self._one = self._rows[0] if self._rows else None
        else:
            self.store.write(statement, params, self)
        return self

    async def fetchone(self):
        return self._one

    async def fetchall(self):
        assert self._select
        return list(self._rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConnection:
    def __init__(self, store: "FakeStore"):
        self.store = store

    def cursor(self, row_factory=None):
        return FakeCursor(self.store)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakePool:
    def __init__(self, store: "FakeStore"):
        self.store = store

    def connection(self):
        return FakeConnection(self.store)


class FakeStore:
    def __init__(self):
        self.sessions: dict[int, dict] = {1: {
            "id": 1, "server_name": SERVER, "started": NOW,
            "ended": NOW + timedelta(minutes=5),
        }}
        self.players = {"ucid-1": {"ucid": "ucid-1", "name": "Falcon-7"}}
        self.tables: set[str] = {"tacview_recordings", "tacview_aircraft"}
        self.recordings: list[dict] = []
        self.aircraft: list[dict] = []
        self.checkpoints: list[dict] = []
        self.clips: list[dict] = []
        self.checkpoint_queries = 0
        self._clip_id = 0

    def add_recording(self, recording_id: int, *, server_name: str | None = SERVER,
                      path: str = "sortie.acmi", duration: float = 100.0,
                      reference_time: datetime | None = None,
                      recording_time: datetime | None = None) -> None:
        self.recordings.append({
            "id": recording_id, "node_name": "node-1", "server_name": server_name,
            "root": ROOT, "path": path, "duration": duration,
            "reference_time": reference_time or NOW - timedelta(seconds=60),
            "recording_time": recording_time,
        })

    def add_aircraft(self, recording_id: int, pilot: str, *, player_ucid: str | None = None,
                     created_offset: float = 20.0, deleted_offset: float = 80.0) -> None:
        self.aircraft.append({
            "recording_id": recording_id, "object_id": 1, "pilot": pilot,
            "player_ucid": player_ucid, "created_offset": created_offset,
            "deleted_offset": deleted_offset,
        })

    def read(self, statement: str, params: tuple) -> list[dict]:
        if statement.startswith("SELECT to_regclass(%s) AS present"):
            return [{"present": params[0] if params[0] in self.tables else None}]
        if statement.startswith("SELECT 1 AS present FROM ac_clips WHERE flag_id = %s LIMIT 1"):
            found = any(clip["flag_id"] == int(params[0]) for clip in self.clips)
            return [{"present": 1}] if found else []
        if statement.startswith("SELECT server_name, started, ended FROM ac_sessions WHERE id = %s"):
            session = self.sessions.get(int(params[0]))
            return [dict(session)] if session else []
        if statement.startswith("SELECT name FROM players WHERE ucid = %s"):
            player = self.players.get(params[0])
            return [{"name": player["name"]}] if player else []
        if statement.startswith("SELECT r.id, r.node_name, r.root, r.path, r.duration"):
            return self.match_rows(params)
        if statement.startswith(
                "SELECT state, source_size, source_fingerprint FROM tacview_checkpoints"):
            self.checkpoint_queries += 1
            recording_id, start = int(params[0]), float(params[1])
            rows = [dict(row) for row in self.checkpoints
                    if row["recording_id"] == recording_id
                    and row["offset_seconds"] <= start]
            rows.sort(key=lambda row: row["offset_seconds"], reverse=True)
            return rows[:1]
        raise AssertionError(f"unmodelled read: {statement}")

    def match_rows(self, params: tuple) -> list[dict]:
        server_name, ended, started, ucid, player_name, pilot_name = params
        rows: list[dict] = []
        for rec in self.recordings:
            if rec["server_name"] not in (None, server_name):
                continue
            rec_start = rec["recording_time"] or rec["reference_time"]
            rec_end = rec_start + timedelta(seconds=float(rec["duration"] or 0))
            if not (rec_start < ended and rec_end > started):
                continue
            for aircraft in self.aircraft:
                if aircraft["recording_id"] != rec["id"]:
                    continue
                matched = aircraft["player_ucid"] == ucid or (
                    aircraft["player_ucid"] is None and pilot_name != ""
                    and (aircraft["pilot"] or "").lower() == pilot_name.lower())
                if not matched:
                    continue
                rows.append({
                    "id": rec["id"], "node_name": rec["node_name"], "root": rec["root"],
                    "path": rec["path"], "duration": rec["duration"],
                    "object_id": aircraft["object_id"], "pilot": aircraft["pilot"],
                    "player_ucid": aircraft["player_ucid"],
                    "created_offset": aircraft["created_offset"],
                    "deleted_offset": aircraft["deleted_offset"],
                })
        rows.sort(key=lambda row: (row["id"], row["created_offset"], row["object_id"]))
        return rows

    def write(self, statement: str, params: tuple, cursor: FakeCursor) -> None:
        if statement.startswith("INSERT INTO ac_clips"):
            assert "ON CONFLICT (flag_id, recording_id) DO NOTHING" in statement
            flag_id, session_id, ucid, recording_id, path, start_s, end_s = params
            if any(clip["flag_id"] == flag_id and clip["recording_id"] == recording_id
                   for clip in self.clips):
                cursor._one = None
                cursor.rowcount = 0
                return
            self._clip_id += 1
            self.clips.append({
                "id": self._clip_id, "flag_id": flag_id, "session_id": session_id,
                "ucid": ucid, "recording_id": recording_id, "path": path,
                "start_s": start_s, "end_s": end_s, "created": NOW,
            })
            cursor._one = {"id": self._clip_id}
            cursor.rowcount = 1
            return
        raise AssertionError(f"unmodelled write: {statement}")


class FakeNode:
    def __init__(self, files: dict[str, bytes] | None = None):
        self.files = dict(files or {})
        self.dirs: set[str] = set()
        self.dir_calls: list[str] = []
        self.calls: list[tuple] = []
        self.write_calls: list[tuple] = []
        self.window_calls: list[tuple] = []
        self.fail_write: Exception | None = None
        self.fail_dir: Exception | None = None
        self.write_status = UploadStatus.OK
        self.fail_window: Exception | None = None

    async def create_directory(self, path: str):
        self.dir_calls.append(path)
        self.calls.append(("create_directory", path))
        if self.fail_dir is not None:
            raise self.fail_dir
        self.dirs.add(path)

    async def read_file_window(self, path: str, *, length: int, offset: int | None = None,
                               behind: int | None = None):
        self.window_calls.append((path, length, offset))
        if self.fail_window is not None:
            raise self.fail_window
        if path not in self.files:
            raise FileNotFoundError(path)
        data = self.files[path]
        start = int(offset or 0)
        return data[start:start + length], len(data), 0

    async def write_file(self, target: str, source: str, overwrite: bool = False):
        self.write_calls.append((target, source, overwrite))
        self.calls.append(("write_file", target))
        if self.fail_write is not None:
            raise self.fail_write
        if self.write_status != UploadStatus.OK:
            return self.write_status
        if os.path.dirname(target) not in self.dirs:
            raise FileNotFoundError(os.path.dirname(target))
        with open(source, "rb") as handle:
            data = handle.read()
        self.files[target] = data
        return UploadStatus.OK


class FakeServer:
    def __init__(self, node: FakeNode):
        self.name = SERVER
        self.node = node
        self.instance = types.SimpleNamespace(home=HOME)


class FakeCtx:
    audit_actor = "tester"

    def __init__(self, pool: FakePool, server: FakeServer | None):
        self.read_pool = pool
        self._server = server

    def resolve_server(self, name: str):
        if self._server is not None and name == self._server.name:
            return self._server
        return None


def _node_for(*paths: str) -> FakeNode:
    return FakeNode({f"{ROOT}/{path}": ACMI for path in paths})


@pytest.mark.asyncio
async def test_collect_matches_two_recordings_including_a_shared_null_root(tmp_path):
    store = FakeStore()
    store.add_recording(7, server_name=SERVER, path="one.acmi")
    store.add_recording(8, server_name=None, path="two.acmi")
    store.add_aircraft(7, "Falcon-7", player_ucid="ucid-1", created_offset=20.0,
                       deleted_offset=80.0)
    store.add_aircraft(8, "falcon-7", player_ucid=None, created_offset=10.0,
                       deleted_offset=60.0)
    node = FakeNode({f"{ROOT}/one.acmi": _acmi_bytes(20.0, 80.0),
                     f"{ROOT}/two.acmi": _acmi_bytes(10.0, 60.0)})
    ctx = FakeCtx(FakePool(store), FakeServer(node))

    written = await clips.collect(ctx, 10, 1, "ucid-1")

    assert [row["recording_id"] for row in written] == [7, 8]
    assert [row["path"] for row in written] == [
        f"{HOME}/Tacview/evidence/ac-10-7.acmi",
        f"{HOME}/Tacview/evidence/ac-10-8.acmi",
    ]
    assert (written[0]["start_s"], written[0]["end_s"]) == (15.0, 85.0)
    assert (written[1]["start_s"], written[1]["end_s"]) == (5.0, 65.0)
    assert len(store.clips) == 2
    for path, expected in ((written[0]["path"], (5.0, 65.0)),
                           (written[1]["path"], (5.0, 55.0))):
        local = tmp_path / path.rsplit("/", 1)[-1]
        local.write_bytes(node.files[path])
        recording = scan(local)
        flights = [track for track in recording.tracks if track.pilot == "Falcon-7"]
        assert len(flights) == 1
        assert (flights[0].created_offset, flights[0].deleted_offset) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["no_tables", "no_recording", "no_aircraft", "no_server"])
async def test_collect_skips_quietly_without_index_or_match(variant):
    store = FakeStore()
    node = _node_for("one.acmi")
    server = FakeServer(node)
    if variant == "no_tables":
        store.tables = set()
    elif variant == "no_recording":
        store.add_aircraft(7, "Falcon-7", player_ucid="ucid-1")
    elif variant == "no_aircraft":
        store.add_recording(7, server_name=SERVER, path="one.acmi")
    elif variant == "no_server":
        store.add_recording(7, server_name=SERVER, path="one.acmi")
        store.add_aircraft(7, "Falcon-7", player_ucid="ucid-1")
        server = None
    ctx = FakeCtx(FakePool(store), server)

    assert await clips.collect(ctx, 10, 1, "ucid-1") == []
    assert store.clips == []
    assert node.write_calls == []


@pytest.mark.asyncio
async def test_collect_short_circuits_when_the_flag_already_has_a_clip():
    store = FakeStore()
    store.add_recording(7, path="one.acmi")
    store.add_aircraft(7, "Falcon-7", player_ucid="ucid-1")
    store.clips.append({"id": 1, "flag_id": 10, "session_id": 1, "ucid": "ucid-1",
                        "recording_id": 7, "path": f"{HOME}/Tacview/evidence/ac-10-7.acmi",
                        "start_s": 15.0, "end_s": 85.0, "created": NOW})
    node = _node_for("one.acmi")
    ctx = FakeCtx(FakePool(store), FakeServer(node))

    assert await clips.collect(ctx, 10, 1, "ucid-1") == []
    assert len(store.clips) == 1
    assert node.window_calls == []
    assert node.write_calls == []


@pytest.mark.asyncio
async def test_schedule_runs_one_task_per_finding_and_drain_settles_it():
    store = FakeStore()
    store.add_recording(7, path="one.acmi")
    store.add_aircraft(7, "Falcon-7", player_ucid="ucid-1")
    node = _node_for("one.acmi")
    ctx = FakeCtx(FakePool(store), FakeServer(node))

    first = clips.schedule(ctx, 10, 1, "ucid-1")
    second = clips.schedule(ctx, 10, 1, "ucid-1")
    assert first is not None and second is None
    await clips.drain()
    assert len(store.clips) == 1
    assert clips.task_for(10) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
async def test_checkpoint_seed_is_used_and_a_stale_identity_falls_back(monkeypatch, stale):
    store = FakeStore()
    store.tables = {"tacview_recordings", "tacview_aircraft", "tacview_checkpoints"}
    store.add_recording(7, path="one.acmi")
    store.add_aircraft(7, "Falcon-7", player_ucid="ucid-1", created_offset=20.0,
                       deleted_offset=80.0)
    state = {0: {"ReferenceTime": "2026-12-27T19:59:00Z"}}
    payload = pack(state, 0.0, "#0", "text/acmi/tacview", "2.2",
                   datetime(2026, 12, 27, 19, 59, 0))
    fingerprint = hashlib.sha1(ACMI[:4096]).hexdigest()
    store.checkpoints.append({
        "recording_id": 7, "offset_seconds": 0.0, "marker": "#0", "state": payload,
        "source_size": len(ACMI) + (1 if stale else 0), "source_fingerprint": fingerprint,
    })
    node = _node_for("one.acmi")
    ctx = FakeCtx(FakePool(store), FakeServer(node))

    seen: list[bool] = []
    real_trim = clips.trim_stream

    def spy(chunks, write, start, end, seed=None):
        seen.append(seed is not None)
        return real_trim(chunks, write, start, end, seed=seed)

    monkeypatch.setattr(clips, "trim_stream", spy)

    written = await clips.collect(ctx, 10, 1, "ucid-1")
    assert len(written) == 1
    assert store.checkpoint_queries == 1
    assert seen == [not stale]
    assert (written[0]["start_s"], written[0]["end_s"]) == (15.0, 85.0)
    assert node.files[written[0]["path"]].startswith(b"\xef\xbb\xbfFileType=text/acmi/tacview")


@pytest.mark.asyncio
async def test_a_duplicate_clip_row_is_kept_once_and_never_raises():
    store = FakeStore()
    pool = FakePool(store)
    first = await clips._insert_clip(pool, 10, 1, "ucid-1", 17,
                                     f"{HOME}/Tacview/evidence/ac-10-17.acmi", 15.0, 85.0)
    duplicate = await clips._insert_clip(pool, 10, 1, "ucid-1", 17,
                                         f"{HOME}/Tacview/evidence/ac-10-17.acmi", 15.0, 85.0)
    assert first is not None
    assert duplicate is None
    assert len(store.clips) == 1
    assert store.clips[0]["id"] == first


@pytest.mark.asyncio
async def test_an_empty_player_name_matches_no_aircraft():
    store = FakeStore()
    store.players["ucid-1"]["name"] = ""
    store.add_recording(7, path="one.acmi")
    store.add_aircraft(7, "", player_ucid=None)
    store.add_aircraft(7, "Falcon-7", player_ucid=None)
    node = _node_for("one.acmi")
    ctx = FakeCtx(FakePool(store), FakeServer(node))

    assert await clips.collect(ctx, 10, 1, "ucid-1") == []
    assert store.clips == []
    assert node.window_calls == []
    assert node.write_calls == []


@pytest.mark.asyncio
async def test_request_clip_schedules_the_findings_collect_with_its_ids(monkeypatch):
    store = FakeStore()
    ctx = FakeCtx(FakePool(store), None)
    calls: list[tuple] = []

    class _Task:
        def done(self):
            return False

    def fake_schedule(ctx_arg, flag_id, session_id, ucid):
        calls.append((flag_id, session_id, ucid))
        return _Task()

    monkeypatch.setattr(clips, "schedule", fake_schedule)

    result = await clips.request_clip(ctx, 10, 1, "ucid-1")

    assert result.success
    assert result.data["scheduled"] is True
    assert calls == [(10, 1, "ucid-1")]


@pytest.mark.asyncio
async def test_request_clip_is_a_noop_when_the_finding_already_has_a_clip(monkeypatch):
    store = FakeStore()
    store.clips.append({"id": 1, "flag_id": 10, "session_id": 1, "ucid": "ucid-1",
                        "recording_id": 7, "path": f"{HOME}/Tacview/evidence/ac-10-7.acmi",
                        "start_s": 15.0, "end_s": 85.0, "created": NOW})
    ctx = FakeCtx(FakePool(store), None)
    started: list[tuple] = []
    monkeypatch.setattr(clips, "schedule", lambda *args: started.append(args))

    result = await clips.request_clip(ctx, 10, 1, "ucid-1")

    assert result.success
    assert result.data["scheduled"] is False
    assert result.data["exists"] is True
    assert started == []
    assert len(store.clips) == 1


@pytest.mark.asyncio
async def test_request_clip_reports_a_running_collection_without_starting_another(monkeypatch):
    store = FakeStore()
    ctx = FakeCtx(FakePool(store), None)
    running = types.SimpleNamespace(done=lambda: False)
    started: list[tuple] = []
    monkeypatch.setattr(clips, "task_for", lambda flag_id: running)
    monkeypatch.setattr(clips, "schedule", lambda *args: started.append(args))

    result = await clips.request_clip(ctx, 10, 1, "ucid-1")

    assert result.success
    assert result.data["scheduled"] is False
    assert result.data["running"] is True
    assert started == []
    assert result.message == "The Tacview clip of finding 10 is already being collected."


@pytest.mark.asyncio
async def test_request_clip_writes_an_audit_entry(monkeypatch):
    store = FakeStore()
    ctx = FakeCtx(FakePool(store), None)
    entries: list[tuple] = []

    class _Bot:
        async def audit(self, event, server=None, actor=None):
            entries.append((event, server, actor))

    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx_arg: _Bot())
    monkeypatch.setattr(clips, "schedule", lambda *args: types.SimpleNamespace(done=lambda: False))

    result = await clips.request_clip(ctx, 10, 1, "ucid-1")

    assert result.success
    assert result.data["audit"] == "recorded"
    assert entries and "collect clip" in entries[0][0]
    assert entries[0][2] == "tester"


def test_the_match_sql_guards_the_pilot_name_fallback_with_a_non_empty_name():
    assert "a.player_ucid IS NULL AND %s <> ''" in clips._MATCH_SQL
    assert "LOWER(a.pilot) = LOWER(%s)" in clips._MATCH_SQL


@pytest.mark.asyncio
async def test_clip_store_creates_the_evidence_directory_before_writing():
    store = FakeStore()
    store.add_recording(7, path="one.acmi")
    store.add_aircraft(7, "Falcon-7", player_ucid="ucid-1")
    node = _node_for("one.acmi")
    ctx = FakeCtx(FakePool(store), FakeServer(node))

    written = await clips.collect(ctx, 10, 1, "ucid-1")

    assert len(written) == 1
    assert node.dir_calls == [f"{HOME}/Tacview/evidence"]
    assert node.calls[:2] == [
        ("create_directory", f"{HOME}/Tacview/evidence"),
        ("write_file", f"{HOME}/Tacview/evidence/ac-10-7.acmi"),
    ]


@pytest.mark.asyncio
async def test_failed_directory_creation_stores_no_clip_and_writes_no_row(caplog):
    store = FakeStore()
    store.add_recording(7, path="one.acmi")
    store.add_aircraft(7, "Falcon-7", player_ucid="ucid-1")
    node = _node_for("one.acmi")
    node.fail_dir = PermissionError("cannot create directory")
    ctx = FakeCtx(FakePool(store), FakeServer(node))

    with caplog.at_level(logging.ERROR, logger=clips.log.name):
        written = await clips.collect(ctx, 10, 1, "ucid-1")

    assert written == []
    assert store.clips == []
    assert node.write_calls == []
