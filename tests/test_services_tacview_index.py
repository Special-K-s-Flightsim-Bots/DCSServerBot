"""The replay index, run as a node service: an export directory turned into recording rows.

Every pin drives ``services.tacview.service`` against an in-memory store, so nothing here needs a
Postgres. The ACMI fixtures are written the way a DCS export writes them.

The service reads its own document instead of asking a ``Server``, so an instance is indexed while
it is stopped and while it runs; nothing here ever builds one.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import types
import zipfile

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

import pytest

from core.plugin import declared_version
from core.tacview import scan
from services.tacview import service as tacview_service
from services.tacview.service import (
    AircraftRow,
    BackfillRow,
    RecordingRow,
    Root,
    SyncResult,
    TacviewService,
    due,
    export_path,
    instance_settings,
    list_directory,
    read_recording,
    roots,
    sync,
)

#: Pilot01 and Pilot02 fly from the first frame, Pilot07 joins at 30 s, ``Player#001-03`` is a
#: human slot inside group ``Aerial-1``. ``Player#001-02`` (group ``Player``), the building and the
#: missile are not aircraft tracks.
PREAMBLE = """\
FileType=text/acmi/tacview
FileVersion=2.2
0,ReferenceTime=2026-12-01T19:00:00Z
0,RecordingTime=2026-12-01T19:00:05Z
0,Title=Through the Inferno\\, Evasive
0,DataSource=DCS
0,DataRecorder=DCS
"""

BODY = """\
#0
1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Pilot01,Group=Red
2,Type=Air+Rotorcraft,Name=Mi-8MT,Pilot=Pilot02,Group=Blue
3,Type=Ground+Structure,Name=Building
4,Type=Weapon+Missile,Name=AIM-120
5,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Player#001-02,Group=Player
6,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Player#001-03,Group=Aerial-1
#30
1,T=1|2|3|4|5|6
7,Type=Air+FixedWing,Name=F-16C_50,Pilot=Pilot07,Group=Green
#60
-2
#120
1,T=13|14|15|16|17|18
"""


def write_acmi(path, body: str = BODY, preamble: str = PREAMBLE) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (preamble + body).replace("\n", "\r\n")
    path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
    return str(path)


def write_zip_acmi(path, body: str = BODY, preamble: str = PREAMBLE) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (preamble + body).replace("\n", "\r\n")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("recording.acmi", text.encode("utf-8"))
    return str(path)


class CountingReader:
    def __init__(self):
        self.paths: list[str] = []

    def __call__(self, info, root):
        self.paths.append(info.path)
        return read_recording(info, root)


@pytest.fixture
def export(tmp_path):
    root = tmp_path / "Tacview"
    write_acmi(root / "one.acmi")
    write_acmi(root / "nested" / "two.acmi")
    return root


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 1. The pass itself: list, parse the changed files, reconcile, prune


def test_a_fresh_directory_indexes_every_recording_and_every_aircraft(export):
    store = StubStore()
    result = asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))

    assert result.scanned == 2
    assert store.paths() == [(str(export), "nested/two.acmi"), (str(export), "one.acmi")]
    for path in ("one.acmi", "nested/two.acmi"):
        recording = store.row(export, path)
        assert recording.title == "Through the Inferno, Evasive"
        assert recording.reference_time == datetime(2026, 12, 1, 19, 0, 0)
        assert recording.recording_time == datetime(2026, 12, 1, 19, 0, 5)
        assert recording.duration == 120.0
        assert recording.data_source == "DCS"
        assert recording.data_recorder == "DCS"
        assert recording.file.path == path
        assert recording.file.size == os.stat(export / path).st_size
        assert [a.pilot for a in store.aircraft_for(export, path)] == \
            ["Pilot01", "Pilot02", "Player#001-03", "Pilot07"]


def test_a_second_run_over_an_unchanged_tree_writes_nothing(export):
    store = StubStore()
    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))
    store.writes.clear()

    reader = CountingReader()
    result = asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One",
                              read=reader))

    assert reader.paths == []
    assert store.writes == []
    assert store.removals == []
    assert result.written == 0
    assert result.removed == 0


def test_a_changed_mtime_reparses_only_that_file(export):
    store = StubStore()
    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))
    store.writes.clear()
    unchanged = store.row(export, "nested/two.acmi")

    touched = export / "one.acmi"
    stamp = touched.stat().st_mtime
    os.utime(touched, (stamp + 10, stamp + 10))
    reader = CountingReader()
    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One", read=reader))

    assert reader.paths == ["one.acmi"]
    assert store.writes == ["one.acmi"]
    assert store.row(export, "nested/two.acmi") is unchanged


def test_a_changed_size_reparses_only_that_file(export):
    store = StubStore()
    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))
    store.writes.clear()

    write_acmi(export / "nested" / "two.acmi", body=BODY + "#180\n1,T=31|32|33|34|35|36\n")
    reader = CountingReader()
    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One", read=reader))

    assert reader.paths == ["nested/two.acmi"]
    assert store.writes == ["nested/two.acmi"]
    assert store.row(export, "nested/two.acmi").duration == 180.0


def test_a_deleted_file_removes_its_recording_and_its_aircraft(export):
    store = StubStore()
    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))
    assert store.aircraft_for(export, "one.acmi")

    (export / "one.acmi").unlink()
    result = asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))

    assert store.removals == ["one.acmi"]
    assert result.removed == 1
    assert store.row(export, "one.acmi") is None
    assert store.aircraft_for(export, "one.acmi") == []
    assert store.row(export, "nested/two.acmi") is not None


def test_a_zip_acmi_indexes_the_same_as_the_plain_file(export):
    write_zip_acmi(export / "zipped.zip.acmi")
    store = StubStore()
    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))

    plain = store.row(export, "one.acmi")
    packed = store.row(export, "zipped.zip.acmi")
    assert packed.title == plain.title
    assert packed.reference_time == plain.reference_time
    assert packed.duration == plain.duration
    assert packed.aircraft == plain.aircraft
    assert [p.path for p in list_directory(export)] == \
        ["nested/two.acmi", "one.acmi", "zipped.zip.acmi"]


def test_empty_files_are_skipped(export):
    (export / "empty.acmi").write_bytes(b"")
    assert [info.path for info in list_directory(export)] == ["nested/two.acmi", "one.acmi"]


def test_a_missing_export_directory_writes_nothing(export, tmp_path):
    store = StubStore()
    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))
    store.writes.clear()

    result = asyncio.run(sync(store, str(tmp_path / "gone"), node_name="node-1",
                              server_name="Server One"))

    assert store.writes == []
    assert store.removals == []
    assert result == SyncResult()
    assert len(store.recordings) == 2


def test_the_aircraft_rule_is_scans(export):
    store = StubStore()
    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))

    expected = scan(export / "one.acmi").tracks
    indexed = store.aircraft_for(export, "one.acmi")
    assert [(a.object_id, a.type, a.name, a.pilot, a.group, a.created_offset, a.deleted_offset)
            for a in indexed] == \
        [(t.id, t.types, t.name, t.pilot, t.group, t.created_offset, t.deleted_offset)
         for t in expected]
    # the AI-occupied slot, the building and the missile never become rows
    assert [a.pilot for a in indexed] == ["Pilot01", "Pilot02", "Player#001-03", "Pilot07"]


def test_two_export_roots_on_one_node_keep_both_servers_recordings(tmp_path):
    """A pass owns its own export directory: it must not retire another instance's rows."""
    server_a = tmp_path / "serverA"
    server_b = tmp_path / "serverB"
    write_acmi(server_a / "m1.acmi")
    write_acmi(server_b / "m2.acmi")
    store = StubStore()

    first = asyncio.run(sync(store, str(server_a), node_name="node-1", server_name="Server A"))
    second = asyncio.run(sync(store, str(server_b), node_name="node-1", server_name="Server B"))

    assert (first.scanned, first.written, first.removed) == (1, 1, 0)
    assert (second.scanned, second.written, second.removed) == (1, 1, 0)
    assert store.removals == []
    assert store.paths() == [(str(server_a), "m1.acmi"), (str(server_b), "m2.acmi")]
    assert store.server(server_a, "m1.acmi") == "Server A"
    assert store.server(server_b, "m2.acmi") == "Server B"
    assert [a.pilot for a in store.aircraft_for(server_a, "m1.acmi")] == \
        ["Pilot01", "Pilot02", "Player#001-03", "Pilot07"]
    assert [a.pilot for a in store.aircraft_for(server_b, "m2.acmi")] == \
        ["Pilot01", "Pilot02", "Player#001-03", "Pilot07"]


def test_one_directory_shared_by_two_instances_stays_one_row_per_file(export):
    """The root is part of the key, so the same directory indexed twice is still one set of rows."""
    store = StubStore()

    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server A"))
    second = asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server B"))

    assert (second.written, second.removed) == (0, 0)
    assert store.paths() == [(str(export), "nested/two.acmi"), (str(export), "one.acmi")]
    assert len(store.recordings) == 2

    # a file that changed is rewritten in place: still one row, now named after the last writer
    touched = export / "one.acmi"
    stamp = touched.stat().st_mtime
    os.utime(touched, (stamp + 10, stamp + 10))
    third = asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server B"))

    assert (third.written, third.removed) == (1, 0)
    assert store.paths() == [(str(export), "nested/two.acmi"), (str(export), "one.acmi")]
    assert store.server(export, "one.acmi") == "Server B"


def test_an_unchanged_pass_over_both_roots_deletes_nothing(tmp_path):
    """Control: scoping by root must not stop a pass from recognising its own unchanged tree."""
    server_a = tmp_path / "serverA"
    server_b = tmp_path / "serverB"
    write_acmi(server_a / "m1.acmi")
    write_acmi(server_b / "m2.acmi")
    store = StubStore()
    for root, server in ((server_a, "Server A"), (server_b, "Server B")):
        asyncio.run(sync(store, str(root), node_name="node-1", server_name=server))
    store.writes.clear()

    for root, server in ((server_a, "Server A"), (server_b, "Server B")):
        result = asyncio.run(sync(store, str(root), node_name="node-1", server_name=server))
        assert (result.written, result.removed, result.scanned) == (0, 0, 1)

    assert store.writes == []
    assert store.removals == []
    assert len(store.recordings) == 2


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 2. Which instance: the service's own document decides, never a Server


def test_the_export_path_follows_the_tacview_extension():
    from extensions.tacview import TACVIEW_DEFAULT_DIR

    assert export_path({}, {}) == TACVIEW_DEFAULT_DIR
    assert export_path({"extensions": {"Tacview": {"tacviewExportPath": "/node"}}}, {}) == "/node"
    # an instance override wins over the node default
    assert export_path({"extensions": {"Tacview": {"tacviewExportPath": "/node"}}},
                       {"extensions": {"Tacview": {"tacviewExportPath": "/instance"}}}) == "/instance"


def test_an_instance_carrying_index_and_an_export_path_is_scanned(tmp_path):
    instance = StubInstance("one", _acmi_export(tmp_path / "Tacview"))
    configured = roots({"node-1": {"one": {"index": {}}}}, "node-1", {}, {"one": instance})

    assert configured == [Root(path=str(tmp_path / "Tacview"), server_name="one", minutes=5)]


def test_an_instance_without_index_is_not_scanned(tmp_path):
    instance = StubInstance("one", _acmi_export(tmp_path / "Tacview"))
    assert roots({"node-1": {"one": {"upload": {}}}}, "node-1", {}, {"one": instance}) == []
    # an instance that the document does not mention at all has no switch either
    assert roots({"node-1": {"two": {"index": {}}}}, "node-1", {}, {"one": instance}) == []


def test_an_instance_with_index_but_no_export_path_is_skipped(tmp_path):
    """A blank export path names no directory, so there is nothing to scan."""
    instance = StubInstance("one", {"extensions": {"Tacview": {"tacviewExportPath": ""}}})
    assert roots({"node-1": {"one": {"index": {}}}}, "node-1", {}, {"one": instance}) == []


def test_a_blank_export_path_on_the_node_is_skipped_too(tmp_path):
    instance = StubInstance("one", {})
    assert roots({"node-1": {"one": {"index": {}}}}, "node-1",
                 {"extensions": {"Tacview": {"tacviewExportPath": ""}}}, {"one": instance}) == []


def test_a_default_block_applies_to_every_instance(tmp_path):
    one = StubInstance("one", _acmi_export(tmp_path / "one"))
    two = StubInstance("two", _acmi_export(tmp_path / "two"))
    configured = roots({"DEFAULT": {"index": {"minutes": 15}},
                        "node-1": {"one": {"upload": {}}}},
                       "node-1", {}, {"one": one, "two": two})

    assert [(Path(root.path).name, root.minutes, root.server_name) for root in configured] == \
        [("one", 15, "one"), ("two", 15, "two")]
    assert instance_settings({"DEFAULT": {"index": {"minutes": 15}},
                              "node-1": {"one": {"upload": {}}}}, "node-1", "one") == \
        {"index": {"minutes": 15}, "upload": {}}


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 3. Dedupe by root, and the interval that applies to it


def test_a_recording_of_zero_bytes_is_named(tmp_path):
    """A name the recorder has created and not written to is dropped by the listing; say it exists."""
    root = tmp_path / "exports"
    (root / "nested").mkdir(parents=True)
    (root / "empty.txt.acmi").write_bytes(b"")
    (root / "nested" / "also-empty.zip.acmi").write_bytes(b"")
    (root / "full.acmi").write_text("FileType=text/acmi/tacview\n", encoding="utf-8")

    assert tacview_service.zero_byte_recordings(root) == ["empty.txt.acmi", "nested/also-empty.zip.acmi"]


def test_an_empty_export_directory_is_named_once(tmp_path, caplog):
    """A pass that finds no recording says so once, at DEBUG: the log stays readable, the detail is
    still there when it is asked for."""
    service = object.__new__(tacview_service.TacviewService)
    service._empty_roots = set()
    service._first_seen = set()
    empty = tacview_service.Root(path=str(tmp_path / "empty"), server_name=None, minutes=5)
    full = tacview_service.Root(path=str(tmp_path / "full"), server_name=None, minutes=5)

    with caplog.at_level(logging.DEBUG, logger=tacview_service.__name__):
        service._report(empty, tacview_service.SyncResult())
        service._report(empty, tacview_service.SyncResult())           # a second pass stays quiet
        service._report(full, tacview_service.SyncResult(scanned=2, written=2))

    lines = [record.message for record in caplog.records]
    assert lines.count(f"Tacview index: no *.acmi recording under {empty.path} - nothing to index.") == 1
    # one INFO line per directory at start, with the counts that say what happened
    info = [r.message for r in caplog.records if r.levelno == logging.INFO]
    assert info == [
        f"Tacview index: first pass over {empty.path}: 0 recording(s), 0 written, 0 failed.",
        f"Tacview index: first pass over {full.path}: 2 recording(s), 2 written, 0 failed.",
        f"Tacview index for {full.path}: 2 written, 0 removed, 0 failed.",
    ]


class _SpentClock:
    """A clock whose every ``monotonic()`` reading spends a second of the pass's budget.

    ``time.monotonic()`` is not fine-grained everywhere — Windows answers it at ~15.6 ms — so a pin
    that reads a budget in microseconds is deciding on the host's tick rather than on the pass: six
    small files can be parsed inside one tick and the budget never appears spent.
    """

    def __init__(self) -> None:
        self._now = 0.0

    def time(self) -> float:
        return 1796000000.0

    def monotonic(self) -> float:
        self._now += 1.0
        return self._now


def test_a_pass_stops_at_its_budget_and_the_next_one_continues(tmp_path, monkeypatch):
    """A first pass over gigabytes is sliced: it stops at the budget and the next pass picks up the
    rest without reading a row it already wrote."""
    root = tmp_path / "exports"
    root.mkdir()
    for index in range(6):
        write_acmi(root / f"{index}.acmi")
    store = StubStore()
    monkeypatch.setattr(tacview_service, "time", _SpentClock())

    first = asyncio.run(sync(store, str(root), node_name="n1", server_name="S", budget=1e-6))
    assert (first.scanned, first.written, first.pending) == (6, 1, 5)
    assert first.truncated

    written, passes, result = first.written, 1, first
    while result.truncated and passes < 10:
        result = asyncio.run(sync(store, str(root), node_name="n1", server_name="S", budget=1e-6))
        written += result.written
        passes += 1

    # every slice reads exactly one more file, and no file is read twice
    assert (written, passes, result.pending) == (6, 6, 0)


def test_a_packed_recording_and_its_text_member_are_one_row(tmp_path):
    """DCS leaves ``X.zip.acmi`` and ``X.txt.acmi`` behind for the same sortie: the library lists the
    flight once — the packed recording — and the text member is neither indexed nor forgotten."""
    root = tmp_path / "exports"
    root.mkdir()
    write_zip_acmi(root / "sortie.zip.acmi")
    write_acmi(root / "sortie.txt.acmi")

    assert [info.path for info in list_directory(root)] == ["sortie.zip.acmi"]

    store = StubStore()
    result = asyncio.run(sync(store, str(root), node_name="n1", server_name="S"))
    assert (result.scanned, result.written) == (1, 1)
    assert store.writes == ["sortie.zip.acmi"]


def test_the_text_member_is_indexed_once_the_packed_recording_is_gone(tmp_path):
    root = tmp_path / "exports"
    root.mkdir()
    write_zip_acmi(root / "sortie.zip.acmi")
    write_acmi(root / "sortie.txt.acmi")
    store = StubStore()
    asyncio.run(sync(store, str(root), node_name="n1", server_name="S"))

    (root / "sortie.zip.acmi").unlink()
    result = asyncio.run(sync(store, str(root), node_name="n1", server_name="S"))

    # the sortie's row MOVES onto the surviving member: it is written once more and never pruned,
    # so the id a visitor holds keeps naming the recording
    assert (result.written, result.removed) == (1, 0)
    assert store.writes == ["sortie.zip.acmi", "sortie.txt.acmi"]
    assert store.paths(node="n1") == [(str(root), "sortie.txt.acmi")], "one row, under the member that survived"


def test_a_text_member_of_another_directory_is_its_own_recording(tmp_path):
    root = tmp_path / "exports"
    (root / "monday").mkdir(parents=True)
    write_zip_acmi(root / "monday" / "sortie.zip.acmi")
    write_acmi(root / "sortie.txt.acmi")

    assert [info.path for info in list_directory(root)] == ["monday/sortie.zip.acmi",
                                                           "sortie.txt.acmi"]


def test_a_plain_recording_wins_over_the_packed_one_of_the_same_name(tmp_path):
    root = tmp_path / "exports"
    root.mkdir()
    write_acmi(root / "sortie.txt.acmi")
    write_acmi(root / "sortie.acmi")

    assert [info.path for info in list_directory(root)] == ["sortie.acmi"]


#: the same sortie, ten minutes on: one more human slot appears inside a new group
LATER_FLIGHT = """\
#600
8,Type=Air+FixedWing,Name=F-14B,Pilot=Pilot09,Group=Blue
"""


def test_a_recording_still_being_written_is_read_again_with_its_new_flights(tmp_path):
    """The file a mission is recording right now is re-read on every pass that finds it changed, and
    the row it already has is REPLACED — one row, the flights added since, never a second row."""
    root = tmp_path / "exports"
    root.mkdir()
    path = root / "live.txt.acmi"
    write_acmi(path)
    store = StubStore()

    first = asyncio.run(sync(store, str(root), node_name="n1", server_name="S"))
    before = sorted(track.pilot for track in store.aircraft[("n1", str(root), "live.txt.acmi")])

    write_acmi(path, body=BODY + LATER_FLIGHT)
    second = asyncio.run(sync(store, str(root), node_name="n1", server_name="S"))
    after = sorted(track.pilot for track in store.aircraft[("n1", str(root), "live.txt.acmi")])

    assert (first.written, second.written) == (1, 1)
    assert second.removed == 0
    assert len(store.recordings) == 1
    assert before == ["Pilot01", "Pilot02", "Pilot07", "Player#001-03"]
    assert after == sorted(before + ["Pilot09"])


def test_a_recording_that_did_not_change_is_not_read_again(tmp_path):
    """A pass over an unchanged file re-reads nothing: the last flights of a finished sortie cost
    no parse on every tick."""
    root = tmp_path / "exports"
    root.mkdir()
    write_acmi(root / "done.acmi")
    store = StubStore()

    asyncio.run(sync(store, str(root), node_name="n1", server_name="S"))
    reader = CountingReader()
    second = asyncio.run(sync(store, str(root), node_name="n1", server_name="S", read=reader))

    assert second.written == 0
    assert reader.paths == []


def test_progress_is_info_on_the_first_pass_and_debug_on_every_later_one(caplog):
    """The per-file count is a FIRST-pass diagnostic, never a line the operator reads every interval.

    A directory of gigabytes needs it once, while it is being imported for the first time. The same
    count on every later pass is noise: the directory is re-scanned on an interval and the number
    climbs identically each time, so it reads as a fault instead of telling anyone anything.
    """
    service = object.__new__(tacview_service.TacviewService)
    service._first_seen = set()
    root = types.SimpleNamespace(path="C:/Users/frank/Documents/Tacview")

    with caplog.at_level(logging.DEBUG, logger="services.tacview.service"):
        service._progress(root)(25, 322)
        service._first_seen.add(root.path)          #: what _report does once a first pass ends
        service._progress(root)(25, 322)

    line = "Tacview index: 25/322 files processed from C:/Users/frank/Documents/Tacview."
    levels = [record.levelno for record in caplog.records if record.message == line]
    assert levels == [logging.INFO, logging.DEBUG], levels


def test_a_long_pass_reports_its_progress(tmp_path, monkeypatch):
    """A first pass over gigabytes of ACMI must not look like a fault: it ticks every 25 files."""
    monkeypatch.setattr(tacview_service, "PROGRESS_EVERY", 2)
    root = tmp_path / "exports"
    root.mkdir()
    for index in range(4):
        write_acmi(root / f"{index}.acmi")

    calls: list[tuple[int, int]] = []
    result = asyncio.run(sync(StubStore(), str(root), node_name="n1", server_name="S",
                              progress=lambda done, total: calls.append((done, total))))

    assert (result.scanned, result.written) == (4, 4)
    assert calls == [(2, 4), (4, 4)]


def test_a_pass_with_nothing_to_read_says_nothing(tmp_path, monkeypatch):
    """A restart re-scans every file; the ones already indexed are not work, so no count is printed.

    ``progress`` counts the files the pass WALKS, so an unchanged directory produced the whole
    25/322…300/322 wall on every restart while no file was parsed at all.
    """
    monkeypatch.setattr(tacview_service, "PROGRESS_EVERY", 2)
    root = tmp_path / "exports"
    root.mkdir()
    for index in range(4):
        write_acmi(root / f"{index}.acmi")
    store = StubStore()
    asyncio.run(sync(store, str(root), node_name="n1", server_name="S"))

    calls: list[tuple[int, int]] = []
    second = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                              progress=lambda done, total: calls.append((done, total))))

    assert (second.scanned, second.written) == (4, 0)
    assert calls == []


def test_a_pass_with_a_small_backlog_stays_quiet(tmp_path):
    """Three new recordings finish in a blink: the per-file count is a long-import heartbeat only."""
    root = tmp_path / "exports"
    root.mkdir()
    for index in range(3):
        write_acmi(root / f"{index}.acmi")

    calls: list[tuple[int, int]] = []
    result = asyncio.run(sync(StubStore(), str(root), node_name="n1", server_name="S",
                              progress=lambda done, total: calls.append((done, total))))

    assert (result.scanned, result.written) == (3, 3)
    assert calls == []


def test_rows_are_committed_as_the_pass_reads_them(tmp_path, monkeypatch):
    """A pass that is cancelled must not lose what it already read: rows go in, and are committed, in
    chunks of FLUSH_EVERY rather than only at the end."""
    monkeypatch.setattr(tacview_service, "FLUSH_EVERY", 2)
    root = tmp_path / "exports"
    root.mkdir()
    for index in range(5):
        write_acmi(root / f"{index}.acmi")
    commits: list[int] = []

    async def commit() -> None:
        commits.append(1)

    result = asyncio.run(sync(StubStore(), str(root), node_name="n1", server_name="S",
                              commit=commit))

    assert result.written == 5
    # 2 rows, 2 rows, the last one, then the closing commit after the prune
    assert len(commits) == 4


def test_the_first_tick_says_the_scheduler_runs(caplog):
    """The task loop firing is otherwise invisible: if it does not fire, nothing in the log says so."""
    service = object.__new__(tacview_service.TacviewService)
    service._ticked = False
    service._empty_logged = False
    service._next_due = {}
    service.locals = {"DEFAULT": {"index": {"minutes": 5}}}
    service.node = types.SimpleNamespace(name="N1", locals={}, instances={})
    service.apool = FakePool(FakeConnection())     # the migration gate's read
    service.log = logging.getLogger("tacview.probe")

    with caplog.at_level(logging.DEBUG, logger="tacview.probe"):
        asyncio.run(service.tick())
        asyncio.run(service.tick())

    debug = [r.message for r in caplog.records if r.levelno == logging.DEBUG]
    assert "Tacview index: scheduler running." in debug


def test_a_run_that_never_finishes_is_abandoned_with_a_line(monkeypatch, caplog):
    """A hung pass must not stall the loop silently: the tick gets its timeout and says so."""
    monkeypatch.setattr(tacview_service, "SCAN_TIMEOUT", 0.05)
    service = object.__new__(tacview_service.TacviewService)
    service._ticked = True
    service._empty_logged = False
    service._next_due = {}
    service._first_seen = set()
    service.locals = {"DEFAULT": {"index": {"minutes": 5}}}
    service.node = types.SimpleNamespace(
        name="N1", locals={}, instances={"S1": types.SimpleNamespace(
            locals={"extensions": {"Tacview": {"tacviewExportPath": "/tmp"}}})})
    service.apool = FakePool(FakeConnection())     # the migration gate's read
    service.log = logging.getLogger("tacview.probe")

    async def never_finishes(root):
        await asyncio.sleep(10)

    service.scan = never_finishes          # type: ignore[method-assign]

    with caplog.at_level(logging.ERROR, logger=tacview_service.__name__):
        asyncio.run(service.tick())

    errors = [r.message for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "did not finish within" in errors[0]


def test_the_service_names_the_directories_it_scans(tmp_path, caplog):
    """A running service has to say what it scans: an index that scans nothing looks exactly like an
    index that has stopped working."""
    service = object.__new__(tacview_service.TacviewService)
    service.locals = {"DEFAULT": {"index": {"minutes": 5}}}
    service.node = types.SimpleNamespace(
        name="N1", locals={},
        instances={"S1": types.SimpleNamespace(
            locals={"extensions": {"Tacview": {"tacviewExportPath": str(tmp_path)}}})})
    service.log = logging.getLogger("tacview.probe")

    with caplog.at_level(logging.DEBUG, logger="tacview.probe"):
        service._report_roots()

    assert f"Tacview index: scanning {os.path.abspath(str(tmp_path))} every 5 minute(s)" in caplog.text


def test_the_service_warns_when_an_instance_has_no_index_block(tmp_path, caplog):
    """No ``index`` block means no scan at all, and that must not be silent."""
    service = object.__new__(tacview_service.TacviewService)
    service.locals = {"DEFAULT": {"minutes": 5}}          # a key, but not the one that opts in
    service.node = types.SimpleNamespace(
        name="N1", locals={},
        instances={"S1": types.SimpleNamespace(
            locals={"extensions": {"Tacview": {"tacviewExportPath": str(tmp_path)}}})})
    service.log = logging.getLogger("tacview.probe")

    with caplog.at_level(logging.WARNING, logger="tacview.probe"):
        service._report_roots()

    assert "no export directory to scan" in caplog.text


def test_one_root_per_directory_and_a_shared_root_takes_the_shortest_interval(tmp_path):
    one = StubInstance("one", _acmi_export(tmp_path / "shared"))
    two = StubInstance("two", _acmi_export(tmp_path / "shared"))
    three = StubInstance("three", _acmi_export(tmp_path / "own"))
    configured = roots({"node-1": {"one": {"index": {"minutes": 30}},
                                   "two": {"index": {"minutes": 5}},
                                   "three": {"index": {"minutes": 15}}}},
                       "node-1", {}, {"one": one, "two": two, "three": three})

    assert configured == [
        Root(path=str(tmp_path / "own"), server_name="three", minutes=15),
        Root(path=str(tmp_path / "shared"), server_name=None, minutes=5),
    ]


def test_a_root_is_due_when_its_own_interval_elapsed():
    fast = Root("/fast", "fast", 5)
    slow = Root("/slow", "slow", 30)
    next_due = {"/fast": 100.0, "/slow": 1000.0}

    assert due([fast, slow], next_due, 99.0) == []
    assert due([fast, slow], next_due, 100.0) == [fast]
    assert due([fast, slow], next_due, 1000.0) == [fast, slow]
    # a directory never scanned before is due at once
    assert due([fast], {}, 0.0) == [fast]


@pytest.mark.asyncio
async def test_a_second_tick_inside_the_interval_scans_nothing(tmp_path):
    root = tmp_path / "Tacview"
    write_acmi(root / "one.acmi")
    conn = FakeConnection()
    service = _service(tmp_path, {"node-1": {"one": {"index": {"minutes": 5}}}},
                       {"one": StubInstance("one", _acmi_export(root))}, conn=conn)

    await service.tick()
    assert [call for call in conn.calls if "INSERT INTO tacview_recordings" in call[0]]
    conn.calls.clear()

    await service.tick()
    # the migration gate is one indexed read per tick and is not a scan
    assert [call for call in conn.calls if not call[0].startswith("SELECT version FROM plugins")] == []
    assert set(service._next_due) == {str(root)}
    assert service._next_due[str(root)] - time.monotonic() > 4 * 60


@pytest.mark.asyncio
async def test_a_shared_root_is_scanned_on_the_shortest_interval(tmp_path):
    root = tmp_path / "Tacview"
    write_acmi(root / "one.acmi")
    instances = {"slow": StubInstance("slow", _acmi_export(root)),
                 "fast": StubInstance("fast", _acmi_export(root))}
    conn = FakeConnection()
    service = _service(tmp_path, {"node-1": {"slow": {"index": {"minutes": 30}},
                                             "fast": {"index": {"minutes": 1}}}},
                       instances, conn=conn)

    await service.tick()

    # one pass for the shared directory, not one per instance
    assert len([call for call in conn.calls if "INSERT INTO tacview_recordings" in call[0]]) == 1
    # and its next scan waits for the shortest of the two intervals
    assert service._next_due[str(root)] - time.monotonic() <= 60.0


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 4. The tick, against the plugin's tables


@pytest.mark.asyncio
async def test_a_stopped_instance_is_indexed(tmp_path):
    """The case the plugin could not do: no Server object exists while the instance is off."""
    root = tmp_path / "Tacview"
    write_acmi(root / "one.acmi")
    instance = StubInstance("one", _acmi_export(root), server=None)
    conn = FakeConnection()
    service = _service(tmp_path, {"node-1": {"one": {"index": {}}}}, {"one": instance}, conn=conn)

    await service.tick()

    inserts = [call for call in conn.calls if "INSERT INTO tacview_recordings" in call[0]]
    assert len(inserts) == 1
    # node, the instance's own name, the resolved root, then the file
    assert inserts[0][1][:3] == ("node-1", "one", str(root))
    assert len(conn.many[0][1]) == 4


@pytest.mark.asyncio
async def test_two_instances_with_two_roots_keep_both_sets_of_rows_in_one_pass(tmp_path):
    one = tmp_path / "one"
    two = tmp_path / "two"
    write_acmi(one / "m1.acmi")
    write_acmi(two / "m2.acmi")
    conn = FakeConnection()
    service = _service(tmp_path, {"node-1": {"one": {"index": {}}, "two": {"index": {}}}},
                       {"one": StubInstance("one", _acmi_export(one)),
                        "two": StubInstance("two", _acmi_export(two))}, conn=conn)

    await service.tick()

    inserts = [call[1] for call in conn.calls if "INSERT INTO tacview_recordings" in call[0]]
    assert [(params[0], params[1], params[2], params[3]) for params in inserts] == \
        [("node-1", "one", str(one), "m1.acmi"), ("node-1", "two", str(two), "m2.acmi")]


@pytest.mark.asyncio
async def test_two_instances_sharing_one_root_give_one_row_per_file_and_no_server_name(tmp_path):
    root = tmp_path / "Tacview"
    write_acmi(root / "one.acmi")
    write_acmi(root / "nested" / "two.acmi")
    conn = FakeConnection()
    service = _service(tmp_path, {"node-1": {"one": {"index": {}}, "two": {"index": {}}}},
                       {"one": StubInstance("one", _acmi_export(root)),
                        "two": StubInstance("two", _acmi_export(root))}, conn=conn)

    await service.tick()

    inserts = [call[1] for call in conn.calls if "INSERT INTO tacview_recordings" in call[0]]
    assert [params[3] for params in inserts] == ["nested/two.acmi", "one.acmi"]
    # no single instance owns the directory, so its rows carry no server name
    assert [params[1] for params in inserts] == [None, None]
    assert [params[2] for params in inserts] == [str(root), str(root)]


@pytest.mark.asyncio
async def test_a_missing_table_is_reported_once_and_never_created(tmp_path, caplog):
    root = tmp_path / "Tacview"
    write_acmi(root / "one.acmi")
    conn = FakeConnection(tables=False)
    service = _service(tmp_path, {"node-1": {"one": {"index": {}}}},
                       {"one": StubInstance("one", _acmi_export(root))}, conn=conn)

    with caplog.at_level(logging.WARNING):
        await service.tick()
        await service.tick()

    assert not [call for call in conn.calls
                if "INSERT INTO tacview_recordings" in call[0] or "CREATE" in call[0]]
    assert len([record for record in caplog.records if "tables are missing" in record.message]) == 1


def _inserts(conn):
    return [call for call in conn.calls if "INSERT INTO tacview_recordings" in call[0]]


def _probes(conn):
    return [call for call in conn.calls if call[0].startswith("SELECT to_regclass")]


@pytest.mark.asyncio
async def test_a_tick_whose_pool_raises_neither_propagates_nor_ends_the_index(tmp_path):
    """A dead pool used to raise out of ``tick()``: the tasks loop then stops for good."""
    root = tmp_path / "Tacview"
    write_acmi(root / "one.acmi")
    conn = FakeConnection()
    # call 1 is the migration gate's read, call 2 the table probe
    pool = FakePool(conn, fail_calls=(2,))
    service = _service(tmp_path, {"node-1": {"one": {"index": {}}}},
                       {"one": StubInstance("one", _acmi_export(root))}, None, pool=pool)

    # the table probe's connection raises; the tick swallows it and writes nothing
    await service.tick()
    assert _inserts(conn) == []

    # the next tick, once the root's interval elapsed, scans the directory as usual
    service._next_due = {}
    await service.tick()
    assert len(_inserts(conn)) == 1


@pytest.mark.asyncio
async def test_one_root_failing_still_scans_the_other_root(tmp_path):
    one = tmp_path / "one"
    two = tmp_path / "two"
    write_acmi(one / "m1.acmi")
    write_acmi(two / "m2.acmi")
    conn = FakeConnection()
    # the connection count: the gate (1), the probe (2), then the sync of ``one`` (3)
    pool = FakePool(conn, fail_calls=(3,))
    service = _service(tmp_path, {"node-1": {"one": {"index": {"minutes": 5}},
                                             "two": {"index": {"minutes": 5}}}},
                       {"one": StubInstance("one", _acmi_export(one)),
                        "two": StubInstance("two", _acmi_export(two))}, None, pool=pool)

    await service.tick()

    assert [params[3] for _sql, params in _inserts(conn)] == ["m2.acmi"]
    # the failed root keeps a deadline of its own interval, it is not retried on every tick
    assert service._next_due[str(one)] - time.monotonic() > 4 * 60
    conn.calls.clear()
    service._next_due = {}
    await service.tick()
    # and it is scanned on the tick after the failure, beside the other root
    assert sorted(params[3] for _sql, params in _inserts(conn)) == ["m1.acmi", "m2.acmi"]


@pytest.mark.asyncio
async def test_a_failed_scan_makes_the_next_tick_probe_the_tables_again(tmp_path, caplog):
    root = tmp_path / "Tacview"
    write_acmi(root / "one.acmi")
    conn = FakeConnection()
    # call 1 is the gate's read, call 2 the probe, and call 3 the sync that fails and drops the
    # cached table answer
    pool = FakePool(conn, fail_calls=(3,))
    service = _service(tmp_path, {"node-1": {"one": {"index": {}}}},
                       {"one": StubInstance("one", _acmi_export(root))}, None, pool=pool)

    await service.tick()
    assert len(_probes(conn)) == 1  # probed once, then answered from the cache
    assert service._tables_ready is False  # the failed pass dropped the cached answer

    # the tables are gone by the next tick: the probe must run again and say so
    conn.tables = (None, None)
    service._next_due = {}
    with caplog.at_level(logging.WARNING):
        await service.tick()

    assert len(_probes(conn)) == 2
    assert _inserts(conn) == []
    assert len([record for record in caplog.records if "tables are missing" in record.message]) == 1


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 5. The store keeps the schema the plugin owns


class FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    async def fetchall(self):
        return self._rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None


class MissingTable(Exception):
    """What Postgres raises for a statement naming a relation that does not exist."""


#: "the fake answers whatever the tacview plugin's own version.py declares": the row of a database
#: whose migration has committed. Any other value is the version the row carries, ``None`` is no row.
DECLARED = object()


class FakeConnection:
    """Records the SQL the store sends; answers the reads it expects.

    ``tables`` is what ``to_regclass`` answers for the plugin's tables: the two names when it
    created them, ``(None, None)`` when it did not. ``players`` is the same answer for the two
    tables of the mission plugin. ``ucids`` is what the column probe answers, and
    ``resolved_rows`` is what the name resolution returns: ``(ucid, name)`` pairs.
    ``plugin_version`` is what the ``plugins`` row of the tacview plugin holds — the gate's answer.
    """

    def __init__(self, known_rows=(), recording_id=7, tables=True, ucids=True,
                 resolved_rows=(), unresolved_rows=(), players=True, checkpoints=True,
                 uncheckpointed_rows=(), plugin_version=DECLARED):
        self.known_rows = list(known_rows)
        self.recording_id = recording_id
        self.plugin_version = declared_version("tacview") if plugin_version is DECLARED \
            else plugin_version
        self.tables = ("tacview_recordings", "tacview_aircraft") if tables else (None, None)
        self.players = ("players", "players_hist") if players else (None, None)
        self.checkpoints = ("tacview_checkpoints",) if checkpoints else (None,)
        self.uncheckpointed_rows = list(uncheckpointed_rows)
        self.ucids = ucids
        self.resolved_rows = list(resolved_rows)
        self.unresolved_rows = list(unresolved_rows)
        self.calls: list[tuple[str, Any]] = []
        self.many: list[tuple[str, list]] = []
        self.commits = 0

    async def commit(self) -> None:
        """Counted, not performed: the pass commits its rows as it writes them."""
        self.commits += 1

    async def execute(self, sql, params=None):
        text = " ".join(sql.split())
        self.calls.append((text, params))
        if text.startswith("SELECT version FROM plugins"):
            return FakeCursor([] if self.plugin_version is None else [(self.plugin_version,)])
        if text.startswith("SELECT to_regclass('players')"):
            return FakeCursor(list(self.players))
        if text.startswith("SELECT to_regclass('tacview_checkpoints')"):
            return FakeCursor(list(self.checkpoints))
        if text.startswith("SELECT to_regclass"):
            return FakeCursor(list(self.tables))
        if text.startswith("SELECT 1 FROM information_schema.columns"):
            return FakeCursor([(1,)] if self.ucids else [])
        if text.startswith("SELECT r.path FROM tacview_recordings r"):
            return FakeCursor(self.uncheckpointed_rows)
        if text.startswith("WITH changed AS"):
            if not all(self.players):
                # a statement naming a table that does not exist is an error in Postgres, not an
                # empty answer
                raise MissingTable('relation "players_hist" does not exist')
            return FakeCursor(self.resolved_rows)
        if text.startswith("SELECT r.id, r.reference_time, r.recording_time, a.pilot"):
            return FakeCursor(self.unresolved_rows)
        if text.startswith("SELECT path, size, mtime"):
            return FakeCursor(self.known_rows)
        if text.endswith("RETURNING id"):
            return FakeCursor([(self.recording_id,)])
        return FakeCursor([])

    async def executemany(self, sql, params):
        self.many.append((" ".join(sql.split()), list(params)))
        return FakeCursor([])

    def cursor(self):
        # psycopg's executemany lives on the CURSOR, not on the connection: ``async with conn.cursor()``
        return _FakeCursorContext(self)


class _FakeCursorContext:
    """The cursor of a fake connection: the fake itself, so ``many`` keeps the recorded statements."""

    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc_info):
        return False


@pytest.mark.asyncio
async def test_the_store_keeps_the_schema_keys_and_cascades_its_aircraft(tmp_path):
    from services.tacview.service import IndexStore

    write_acmi(tmp_path / "one.acmi")
    info = list_directory(tmp_path)[0]
    row = read_recording(info, tmp_path)
    root = os.path.abspath(str(tmp_path))

    conn = FakeConnection(known_rows=[("one.acmi", 10, 20.0)])
    store = IndexStore(conn)
    assert await store.known("node-1", root) == {"one.acmi": (10, 20.0)}
    assert conn.calls[0] == (
        "SELECT path, size, mtime FROM tacview_recordings WHERE node_name = %s AND root = %s",
        ("node-1", root))

    await store.put("node-1", root, "Server One", row)
    (insert, put_params) = conn.calls[1]
    assert "INSERT INTO tacview_recordings AS r" in insert
    assert "ON CONFLICT (node_name, root, path) DO UPDATE" in insert
    assert put_params[:6] == ("node-1", "Server One", root, "one.acmi", info.size, info.mtime)
    # the old aircraft rows go before the new ones, so a re-parse cannot leave orphans behind
    assert conn.calls[2] == ("DELETE FROM tacview_aircraft WHERE recording_id = %s", (7,))
    (aircraft_sql, aircraft_params) = conn.many[0]
    assert "INSERT INTO tacview_aircraft" in aircraft_sql
    assert len(aircraft_params) == len(row.aircraft) == 4
    assert aircraft_params[0][:2] == (7, row.aircraft[0].object_id)

    await store.forget("node-1", root, ["one.acmi", "two.acmi"])
    assert conn.calls[-1] == (
        "DELETE FROM tacview_recordings WHERE node_name = %s AND root = %s AND path = ANY(%s)",
        ("node-1", root, ["one.acmi", "two.acmi"]))


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 6. The documents: the plugin refuses index, the service accepts it where the loader globs

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "services" / "tacview" / "schemas"
SERVICE_SCHEMA = SCHEMA_DIR / "tacview_schema.yaml"
PLUGIN_SCHEMA = (Path(__file__).resolve().parents[1]
                 / "plugins" / "tacview" / "schemas" / "tacview_schema.yaml")
PLUGIN_COMMANDS_SCHEMA = (Path(__file__).resolve().parents[1]
                          / "schemas" / "commands_schema.yaml")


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


def test_the_plugin_schema_refuses_a_leftover_index_key(config_dir):
    """The scan lives in the service now: a plugin config still claiming ``index`` is a fault."""
    from core.utils.configwrite import ConfigValidationError, validate_against_schema

    with pytest.raises(ConfigValidationError) as refusal:
        validate_against_schema("DEFAULT:\n  index:\n    minutes: 5\n",
                                [str(PLUGIN_SCHEMA), str(PLUGIN_COMMANDS_SCHEMA)],
                                path=config_dir / "plugins" / "tacview.yaml")
    said = f"{refusal.value.error_path}{refusal.value.errors}{refusal.value}"
    assert "index" in said


def test_the_plugin_schema_still_accepts_an_upload_block(config_dir):
    """Control: the key that remains is accepted, so the refusal above is about ``index`` only."""
    from core.utils.configwrite import validate_against_schema

    validate_against_schema("DEFAULT:\n  upload:\n    channel: 1122334455667788\n",
                            [str(PLUGIN_SCHEMA), str(PLUGIN_COMMANDS_SCHEMA)],
                            path=config_dir / "plugins" / "tacview.yaml")


def test_the_service_schema_is_the_one_the_loader_globs(config_dir):
    """``Service.read_locals`` globs ``services/<name>/schemas/*.yaml``, so the name is the contract."""
    assert [path.name for path in SCHEMA_DIR.glob("*.yaml")] == ["tacview_schema.yaml"]


def test_the_service_schema_accepts_the_default_and_the_node_block(config_dir):
    from core.utils.configwrite import validate_against_schema

    validate_against_schema(
        "DEFAULT:\n"
        "  index:\n"
        "    minutes: 5\n"
        "pytest:\n"
        "  DCS.dcs_serverrelease:\n"
        "    index: {}\n",
        [str(SERVICE_SCHEMA)],
        path=config_dir / "services" / "tacview.yaml")


def test_the_service_schema_refuses_a_second_between_scans(config_dir):
    from core.utils.configwrite import ConfigValidationError, validate_against_schema

    with pytest.raises(ConfigValidationError):
        validate_against_schema("DEFAULT:\n  index:\n    seconds: 5\n",
                                [str(SERVICE_SCHEMA)],
                                path=config_dir / "services" / "tacview.yaml")


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 7. The pilot name resolved to the UCID of the recording's own moment

#: the fixture recordings' ``ReferenceTime``
REFERENCE = datetime(2026, 12, 1, 19, 0, 0)
#: the moment the fixture recording was WRITTEN — what a name is resolved at, not its time zero
RECORDED = datetime(2026, 12, 1, 19, 0, 5)


def one_pilot_export(directory: Path, pilot: str) -> Path:
    """An export holding one recording whose only aircraft flies under *pilot*."""
    write_acmi(directory / "one.acmi",
               body=f"#0\n1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot={pilot},Group=Red\n"
                    f"#60\n1,T=1\n")
    return directory


def ucids(directory: Path, store: StubStore) -> list[str | None]:
    """The UCID of every aircraft of the single recording in *directory*, after one pass."""
    asyncio.run(sync(store, str(directory), node_name="node-1", server_name="Server One"))
    return [aircraft.player_ucid for aircraft in store.aircraft_for(directory, "one.acmi")]


def test_a_pilot_who_renamed_after_the_recording_resolves_to_their_ucid(tmp_path):
    """The old name the ACMI carries is the name ``players_hist`` still knows for that moment."""
    export = one_pilot_export(tmp_path / "Tacview", "OldNick")
    store = StubStore(current={"u-nick": "NewNick"},
                      history=[("u-nick", "OldNick", datetime(2026, 12, 5, 21, 0))])

    assert ucids(export, store) == ["u-nick"]
    # the name the recording carries is untouched
    assert [a.pilot for a in store.aircraft_for(export, "one.acmi")] == ["OldNick"]


def test_a_pilot_who_never_renamed_resolves_from_players(tmp_path):
    """The control: no history row at all, so ``players.name`` is the name at every moment."""
    export = one_pilot_export(tmp_path / "Tacview", "Pilot01")
    store = StubStore(current={"u-stable": "Pilot01"})

    assert ucids(export, store) == ["u-stable"]


def test_a_nick_two_ucids_carried_resolves_to_nothing_and_keeps_the_name(tmp_path):
    """A wrong UCID is worse than none: the ambiguous name stays, the column stays empty."""
    export = one_pilot_export(tmp_path / "Tacview", "Viper")
    store = StubStore(current={"u-a": "Viper", "u-b": "Viper"})

    assert ucids(export, store) == [None]
    assert [a.pilot for a in store.aircraft_for(export, "one.acmi")] == ["Viper"]


def test_an_unknown_pilot_name_resolves_to_nothing_without_an_error(tmp_path):
    """An AI callsign, or a player this database never saw: the recording is still indexed."""
    export = one_pilot_export(tmp_path / "Tacview", "Wingman 1")
    store = StubStore(current={"u-other": "Someone Else"})

    result = asyncio.run(sync(store, str(export), node_name="node-1",
                              server_name="Server One"))

    assert result.written == 1 and result.failed == 0
    assert [a.player_ucid for a in store.aircraft_for(export, "one.acmi")] == [None]
    assert [a.pilot for a in store.aircraft_for(export, "one.acmi")] == ["Wingman 1"]


def test_a_recording_older_than_every_players_row_resolves_to_nothing(tmp_path):
    """No hist row at or after the moment and no row in ``players``: there is nothing to attach."""
    export = one_pilot_export(tmp_path / "Tacview", "OldNick")
    store = StubStore(history=[("u-old", "OldNick", datetime(2026, 1, 1, 12, 0))])

    assert ucids(export, store) == [None]


def test_one_statement_per_recording_carries_all_of_its_distinct_names(export):
    """Two recordings, two statements, each with its own names at its own reference time."""
    store = StubStore(current={"u-1": "Pilot01", "u-2": "Pilot02", "u-3": "Player#001-03",
                               "u-4": "Pilot07"})

    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))

    every = ("Pilot01", "Pilot02", "Pilot07", "Player#001-03")
    # resolved at the moment the file was written, never at its reference (mission) time
    assert store.resolved == [(RECORDED, every), (RECORDED, every)]
    assert [a.player_ucid for a in store.aircraft_for(export, "one.acmi")] == \
        ["u-1", "u-2", "u-3", "u-4"]


def test_the_backfill_resolves_an_already_indexed_recording_in_one_pass(export):
    """Rows written before the column existed are re-resolved from their stored names."""
    store = StubStore(current={"u-nick": "Pilot07-renamed"},
                      history=[("u-nick", "Pilot07", datetime(2026, 12, 5, 21, 0))])
    info = [entry for entry in list_directory(export) if entry.path == "one.acmi"][0]
    row = read_recording(info, str(export))
    row.aircraft = [aircraft for aircraft in row.aircraft if aircraft.pilot == "Pilot07"]
    asyncio.run(store.put("node-1", str(export), "Server One", row))
    assert [a.player_ucid for a in store.aircraft_for(export, "one.acmi")] == [None]
    store.writes.clear()

    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))

    assert "one.acmi" not in store.writes, "the backfill re-parsed a file it did not have to"
    assert [a.player_ucid for a in store.aircraft_for(export, "one.acmi")] == ["u-nick"]
    assert store.attached == [(1, {"Pilot07": "u-nick"})]


def test_a_second_pass_resolves_and_writes_nothing_again(export):
    """Idempotence: a resolved recording is not picked again, and nothing is written twice."""
    store = StubStore(current={"u-1": "Pilot01", "u-2": "Pilot02", "u-3": "Player#001-03",
                               "u-4": "Pilot07"})
    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))
    assert all(aircraft.player_ucid for aircraft in store.aircraft_for(export, "one.acmi"))
    assert store.attached == []
    resolved_once = list(store.resolved)
    aircraft_once = [a.player_ucid for a in store.aircraft_for(export, "one.acmi")]
    store.writes.clear()

    asyncio.run(sync(store, str(export), node_name="node-1", server_name="Server One"))

    assert store.resolved == resolved_once, "a resolved recording was resolved again"
    assert store.attached == [], "a resolved recording was written again"
    assert store.writes == []
    assert [a.player_ucid for a in store.aircraft_for(export, "one.acmi")] == aircraft_once
    assert len([a for a in store.aircraft_for(export, "one.acmi")]) == 4


def test_a_missing_column_leaves_the_ucid_empty_and_still_indexes(tmp_path, caplog, monkeypatch):
    """An agent whose database has not been migrated indexes the pilot name alone, once warned."""
    monkeypatch.setattr(tacview_service, "_ucids_missing_logged", False)
    export = one_pilot_export(tmp_path / "Tacview", "OldNick")
    store = StubStore(current={"u-nick": "OldNick"}, ucids=False)

    with caplog.at_level(logging.WARNING):
        result = asyncio.run(sync(store, str(export), node_name="node-1",
                                  server_name="Server One"))
        second = asyncio.run(sync(store, str(export), node_name="node-1",
                                  server_name="Server One"))

    assert result.written == 1 and second.failed == 0
    assert [a.player_ucid for a in store.aircraft_for(export, "one.acmi")] == [None]
    assert [a.pilot for a in store.aircraft_for(export, "one.acmi")] == ["OldNick"]
    assert store.resolved == [] and store.attached == []
    assert len([record for record in caplog.records if "player_ucid" in record.message]) == 1


@pytest.mark.asyncio
async def test_the_store_resolves_a_name_only_when_one_ucid_carries_it():
    """The grouping is the store's: two UCIDs on one name answer nothing for that name."""
    from services.tacview.service import IndexStore

    conn = FakeConnection(resolved_rows=[("u-a", "Viper"), ("u-b", "Viper"),
                                        ("u-c", "Jester"), (None, "Ghost")])
    answer = await IndexStore(conn).resolve(REFERENCE, ["Viper", "Jester", "Ghost"])

    assert answer == {"Jester": "u-c"}
    (statement, params) = conn.calls[1]
    assert "players_hist" in statement and "FROM players p" in statement
    # a hist row with no time carries nothing to compare
    assert "time IS NOT NULL AND time >= %(t)s" in statement
    assert params == {"t": REFERENCE, "names": ["Viper", "Jester", "Ghost"]}


#: The probe the store sends before it resolves anything.
PLAYERS_PROBE = "SELECT to_regclass('players'), to_regclass('players_hist')"


@pytest.mark.asyncio
async def test_a_database_without_the_player_tables_resolves_nothing(caplog, monkeypatch):
    """An install without the mission plugin: no resolution statement, one info line, no error."""
    from services.tacview.service import IndexStore

    monkeypatch.setattr(tacview_service, "_players_missing_logged", False)
    conn = FakeConnection(players=False)
    with caplog.at_level(logging.INFO, logger=tacview_service.log.name):
        store = IndexStore(conn)
        assert await store.resolve(REFERENCE, ["Pilot01"]) == {}
        # probed once for the whole pass, however many recordings come through it
        assert await store.resolve(REFERENCE, ["Pilot02"]) == {}

    probes = [sql for sql, _ in conn.calls if sql == PLAYERS_PROBE]
    assert len(probes) == 1, f"the player tables were probed {len(probes)} times in one pass"
    assert not [sql for sql, _ in conn.calls if sql.startswith("WITH changed AS")], \
        "the resolution statement was sent against tables that do not exist"
    said = [record for record in caplog.records if "players_hist" in record.getMessage()]
    assert len(said) == 1 and said[0].levelno == logging.INFO


@pytest.mark.asyncio
async def test_the_player_tables_present_still_resolve_a_name():
    """The control: the same store with both tables answers the probe yes and resolves."""
    from services.tacview.service import IndexStore

    conn = FakeConnection(resolved_rows=[("u-1", "Pilot01")])

    assert await IndexStore(conn).resolve(REFERENCE, ["Pilot01"]) == {"Pilot01": "u-1"}
    assert conn.calls[0] == (PLAYERS_PROBE, None)
    assert conn.calls[1][0].startswith("WITH changed AS")


@pytest.mark.asyncio
async def test_a_pass_without_the_player_tables_still_writes_the_recording(tmp_path, monkeypatch):
    """The UCID resolution is missing, the index is not: the recording and its aircraft are written."""
    from services.tacview.service import IndexStore

    monkeypatch.setattr(tacview_service, "_players_missing_logged", False)
    write_acmi(tmp_path / "one.acmi")
    conn = FakeConnection(players=False)

    result = await sync(IndexStore(conn), str(tmp_path), node_name="node-1",
                        server_name="Server One")

    assert result.written == 1 and result.failed == 0
    assert any(sql.startswith("INSERT INTO tacview_recordings AS r") for sql, _ in conn.calls)
    assert not [sql for sql, _ in conn.calls if sql.startswith("WITH changed AS")]
    aircraft = [params for sql, params in conn.many if sql.startswith("INSERT INTO tacview_aircraft")]
    assert len(aircraft) == 1 and len(aircraft[0]) == 4
    # column order: recording_id, object_id, type, name, pilot, player_ucid, ...
    assert [params[5] for params in aircraft[0]] == [None, None, None, None]


@pytest.mark.asyncio
async def test_the_store_probes_the_column_and_writes_the_ucid_with_the_aircraft(tmp_path):
    from services.tacview.service import IndexStore

    write_acmi(tmp_path / "one.acmi")
    info = list_directory(tmp_path)[0]
    row = read_recording(info, tmp_path)
    row.aircraft[0].player_ucid = "u-1"
    root = os.path.abspath(str(tmp_path))

    assert await IndexStore(FakeConnection()).ucids_available() is True
    assert await IndexStore(FakeConnection(ucids=False)).ucids_available() is False

    conn = FakeConnection()
    await IndexStore(conn).put("node-1", root, "Server One", row)
    (aircraft_sql, aircraft_params) = conn.many[0]
    assert "player_ucid" in aircraft_sql
    assert aircraft_params[0][5] == "u-1"
    assert aircraft_params[1][5] is None


@pytest.mark.asyncio
async def test_the_store_attaches_a_ucid_only_to_the_rows_that_carry_none():
    from services.tacview.service import IndexStore

    conn = FakeConnection()
    await IndexStore(conn).attach(11, {"OldNick": "u-nick"})

    (statement, params) = conn.many[0]
    assert "UPDATE tacview_aircraft SET player_ucid" in statement
    assert "player_ucid IS NULL" in statement
    assert params == [("u-nick", 11, "OldNick")]


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# Helpers


class StubStore:
    """An in-memory stand-in for the SQL calls the index makes.

    Rows are keyed the way the table is: node, export root and the file's relative path.
    *current* is ``players`` (UCID → the name in use), *history* is ``players_hist`` (UCID, the name
    it replaced, ``last_seen``): the two carriers a pilot name is resolved against.
    """

    def __init__(self, current: dict[str, str] | None = None,
                 history: Sequence[tuple[str, str, datetime]] = (), ucids: bool = True,
                 checkpoint_table: bool = True):
        self.recordings: dict[tuple[str, str, str], RecordingRow] = {}
        self.aircraft: dict[tuple[str, str, str], list[AircraftRow]] = {}
        self.checkpoints: dict[tuple[str, str, str], list[Any]] = {}
        self.servers: dict[tuple[str, str, str], str | None] = {}
        self.writes: list[str] = []
        self.removals: list[str] = []
        self.current: dict[str, str] = dict(current or {})
        self.history: list[tuple[str, str, datetime]] = list(history)
        #: whether ``tacview_aircraft`` carries ``player_ucid`` at all
        self.ucids = ucids
        #: whether ``tacview_checkpoints`` exists at all
        self.checkpoint_table = checkpoint_table
        #: every ``uncheckpointed`` call, in order: (node, root, one checkpoint interval in seconds)
        self.uncheckpointed_calls: list[tuple[str, str, float]] = []
        #: every ``resolve`` call, in order: (moment, the distinct names of one recording)
        self.resolved: list[tuple[datetime, tuple[str, ...]]] = []
        #: every backfill write, in order: (recording id, the name → ucid map)
        self.attached: list[tuple[int, dict[str, str]]] = []
        self._ids: dict[tuple[str, str, str], int] = {}
        self._next_id = 1

    async def known(self, node_name: str, root: str) -> dict[str, tuple[int, float]]:
        return {path: (row.file.size, row.file.mtime)
                for (node, source, path), row in self.recordings.items()
                if node == node_name and source == root}

    async def put(self, node_name: str, root: str, server_name: str | None,
                  row: RecordingRow, aliases: Sequence[str] = ()) -> None:
        key = (node_name, root, row.file.path)
        if aliases:
            # one sortie keeps ONE row: the oldest id of its members survives and moves onto
            # ``row.file.path``, the newer members' rows are dropped (the real store's _rename_onto)
            stored = [(self._ids[(node_name, root, path)], path)
                      for path in (row.file.path, *aliases)
                      if (node_name, root, path) in self._ids]
            if stored:
                keep_id = min(stored)[0]
                for _id, path in stored:
                    old = (node_name, root, path)
                    self.recordings.pop(old, None)
                    self.aircraft.pop(old, None)
                    self.checkpoints.pop(old, None)
                    self.servers.pop(old, None)
                    self._ids.pop(old, None)
                self._ids[key] = keep_id
        self.recordings[key] = row
        self.aircraft[key] = list(row.aircraft)
        self.checkpoints[key] = list(row.checkpoints)
        self.servers[key] = server_name
        if key not in self._ids:
            self._ids[key] = self._next_id
            self._next_id += 1
        self.writes.append(row.file.path)

    async def attribute(self, node_name: str, root: str, server_name: str | None) -> None:
        """Name every row of one export root after this pass (a shared root carries no server)."""
        for key, current in list(self.servers.items()):
            if key[0] == node_name and key[1] == root and current != server_name:
                self.servers[key] = server_name

    async def forget(self, node_name: str, root: str, paths: Sequence[str]) -> None:
        for path in paths:
            key = (node_name, root, path)
            self.recordings.pop(key, None)
            self.aircraft.pop(key, None)
            self.checkpoints.pop(key, None)
            self.servers.pop(key, None)
            self._ids.pop(key, None)
            self.removals.append(path)

    async def ucids_available(self) -> bool:
        return self.ucids

    async def resolve(self, at: datetime, names: Sequence[str]) -> dict[str, str]:
        """The name → ucid map the pass gets for one recording's names at one moment."""
        self.resolved.append((at, tuple(names)))
        wanted = set(names)
        carried: dict[str, set[str]] = {}
        for ucid in set(self.current) | {ucid for ucid, _name, _time in self.history}:
            later = sorted((moment, name) for owner, name, moment in self.history
                           if owner == ucid and moment is not None and moment >= at)
            if later:
                name = later[0][1]
            elif ucid in self.current:
                name = self.current[ucid]
            else:
                continue
            if name in wanted:
                carried.setdefault(name, set()).add(ucid)
        return {name: next(iter(owners)) for name, owners in carried.items()
                if len(owners) == 1}

    async def unresolved(self, node_name: str, root: str,
                         skip: Sequence[str] = ()) -> list[BackfillRow]:
        skipping = set(skip)
        found: list[BackfillRow] = []
        for key, row in self.recordings.items():
            node, source, path = key
            if node != node_name or source != root or path in skipping:
                continue
            names = sorted({aircraft.pilot for aircraft in self.aircraft.get(key, ())
                            if aircraft.player_ucid is None and aircraft.pilot})
            if names:
                found.append(BackfillRow(recording_id=self._ids[key],
                                         reference_time=row.reference_time,
                                         recording_time=row.recording_time, names=names))
        return found

    async def attach(self, recording_id: int, ucids: Mapping[str, str]) -> None:
        self.attached.append((recording_id, dict(ucids)))
        for key, ident in self._ids.items():
            if ident != recording_id:
                continue
            for aircraft in self.aircraft.get(key, ()):
                if aircraft.player_ucid is None and aircraft.pilot in ucids:
                    aircraft.player_ucid = ucids[aircraft.pilot]

    async def uncheckpointed(self, node_name: str, root: str,
                             minimum_seconds: float) -> list[str]:
        """The stored paths of this root with no checkpoint, long enough to carry one.

        No table answers nothing, and a recording shorter than one interval can never reach a
        boundary, so neither is offered for a re-read (the real store's statement).
        """
        self.uncheckpointed_calls.append((node_name, root, minimum_seconds))
        if not self.checkpoint_table:
            return []
        return sorted(path for (node, source, path), row in self.recordings.items()
                      if node == node_name and source == root
                      and row.duration >= minimum_seconds
                      and not self.checkpoints.get((node, source, path)))

    def row(self, root, path: str, node: str = "node-1") -> Any:
        return self.recordings.get((node, str(root), path))

    def server(self, root, path: str, node: str = "node-1") -> Any:
        return self.servers.get((node, str(root), path))

    def aircraft_for(self, root, path: str, node: str = "node-1") -> list[AircraftRow]:
        return self.aircraft.get((node, str(root), path), [])

    def paths(self, node: str = "node-1") -> list[tuple[str, str]]:
        """Every (root, path) row of one node, sorted."""
        return sorted((source, path) for (owner, source, path) in self.recordings
                      if owner == node)


@dataclass
class StubInstance:
    name: str
    locals: dict
    server: object | None = None
    #: the name a stopped instance reports: the DCS server it ran under. Defaults to the instance
    #: key, which is how these fixtures name their server.
    stored_name: str | None = None

    def __post_init__(self):
        if self.stored_name is None:
            self.stored_name = self.name

    @property
    def server_name(self) -> str | None:
        """The instance's DCS server name — from the running server, else what it last stored."""
        return getattr(self.server, "name", None) if self.server else self.stored_name


class StubNode:
    """What ``Service.__init__`` and a tick touch, and nothing else."""

    def __init__(self, config_dir, instances, node_locals, apool):
        self.name = "node-1"
        self.config_dir = str(config_dir)
        self.config = {"validation": "none"}
        self.pool = None
        self.apool = apool
        self.instances = instances
        self.locals = node_locals
        self.master = False
        self.is_remote = False


class FakePool:
    """``pool.connection()`` handing out *conn*; the calls in *fail_calls* raise instead.

    A raise happens when the connection is asked for, the way a pool answers a dead server or an
    exhausted pool, before any SQL is sent.
    """

    def __init__(self, conn, fail_calls: Sequence[int] = ()):
        self._conn = conn
        self._fail_calls = set(fail_calls)
        self.calls = 0

    def connection(self):
        self.calls += 1
        if self.calls in self._fail_calls:
            raise RuntimeError("connection pool is exhausted")
        conn = self._conn

        class _Context:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Context()


def _acmi_export(directory: Path) -> dict:
    """An instance block naming *directory* as its Tacview export path."""
    return {"extensions": {"Tacview": {"tacviewExportPath": str(directory)}}}


def _service(config_dir, service_locals: dict, instances: dict, conn,
             pool: FakePool | None = None) -> TacviewService:
    """A service whose document is *service_locals* and whose node serves *instances*."""
    node = StubNode(config_dir, instances, {}, pool if pool is not None else FakePool(conn))
    service = TacviewService(node)
    service.locals = service_locals
    return service


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 8. The migration creates our tables and nothing else

MIGRATION_DIR = Path(__file__).resolve().parents[1] / "plugins" / "tacview" / "db"
OUR_TABLES = {"tacview_recordings", "tacview_aircraft", "tacview_checkpoints"}

#: The identifiers after a keyword that is followed by a table name. ``ON`` covers index targets,
#: and the keywords a statement can carry in that position are dropped again below.
_TABLE_REFERENCE = re.compile(
    r"\b(?:FROM|INTO|UPDATE|TABLE|JOIN|ON)\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-z_][a-z0-9_]*)",
    re.IGNORECASE)
_NOT_A_TABLE = {"delete", "conflict", "update", "set", "values", "select", "exists"}


def migration_statements(path: Path) -> list[str]:
    """The statements of a migration file: line comments stripped, split on ``;``."""
    text = "\n".join(line.split("--", 1)[0] for line in path.read_text(encoding="utf-8").splitlines())
    return [part.strip() for part in text.split(";") if part.strip()]


def test_no_migration_statement_names_a_table_the_plugin_does_not_create():
    """``players_hist`` is the mission plugin's: naming it here fails an install that has none."""
    foreign = re.compile(r"\b(players|players_hist)\b", re.IGNORECASE)
    for path in sorted(MIGRATION_DIR.glob("*.sql")):
        for statement in migration_statements(path):
            named = foreign.search(statement)
            assert named is None, \
                f"{path.name} names {named.group(0)} in its statement: {statement[:120]}"


def test_every_table_the_migrations_touch_is_one_of_ours():
    """The surrounding rule: a migration may only create and index the tables it owns."""
    touched: dict[str, str] = {}
    for path in sorted(MIGRATION_DIR.glob("*.sql")):
        for statement in migration_statements(path):
            for name in _TABLE_REFERENCE.findall(statement):
                if name.lower() not in _NOT_A_TABLE:
                    touched.setdefault(name.lower(), statement[:120])
    assert set(touched) <= OUR_TABLES, \
        f"migrations touch foreign tables: {sorted(set(touched) - OUR_TABLES)}"
    # and the files still do create both of them
    assert set(touched) == OUR_TABLES

# --------------------------------------------------------------------------- unreadable files

def _broken_export(root: Path, name: str = "broken.zip.acmi", size: int = 40) -> Path:
    """A file that starts like a zip and holds no readable member header."""
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    path.write_bytes(b"PK\x03\x04" + b"\x00" * size)
    return path


def test_a_broken_export_is_warned_about_once_and_retried_when_it_changes(tmp_path, caplog):
    """A permanently damaged file must not warn on every pass of every interval."""
    root = tmp_path / "exports"
    path = _broken_export(root)
    store = StubStore()
    seen: dict = {}
    calls: list[str] = []

    def read(info, where):
        calls.append(info.path)
        return read_recording(info, where)

    later = time.time() + 10_000      # the file is not freshly written: a failure is worth a warning
    with caplog.at_level(logging.WARNING, logger=tacview_service.__name__):
        first = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                                 read=read, unreadable=seen, now=later))
        second = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                                  read=read, unreadable=seen, now=later))

    assert (first.failed, second.failed) == (1, 0)
    assert calls == ["broken.zip.acmi"]
    warnings = [record for record in caplog.records if "Skipped Tacview recording" in record.message]
    assert len(warnings) == 1

    # the recorder appends to it, so the file changes and the next pass reads it again
    _broken_export(root, size=80)
    asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                     read=read, unreadable=seen, now=later))
    assert calls == ["broken.zip.acmi", "broken.zip.acmi"]


def test_a_failure_on_a_file_still_being_written_is_reported_once(tmp_path, caplog):
    """An export the recorder has not finished is normal and must not fill the log — but the FIRST
    failure is said out loud: a file that never becomes readable while it is being written is
    indistinguishable from an index that is not running."""
    root = tmp_path / "exports"
    _broken_export(root)
    store = StubStore()
    seen: dict = {}
    with caplog.at_level(logging.DEBUG, logger=tacview_service.__name__):
        asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                         unreadable=seen, now=time.time()))
        _broken_export(root, size=60)                 # the recorder appended: read it again
        asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                         unreadable=seen, now=time.time()))

    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1, [record.message for record in warnings]
    assert "cannot be read yet" in warnings[0].message
    assert "not readable yet" in caplog.text


def test_a_zip_still_being_written_is_indexed_from_its_local_headers(tmp_path):
    """The recording's frames are on disk long before the zip's directory is: index them."""
    root = tmp_path / "exports"
    root.mkdir(parents=True, exist_ok=True)
    source = write_acmi(root / "source.acmi")
    text = Path(source).read_text(encoding="utf-8-sig")
    archive = root / "in-progress.zip.acmi"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr("Tacview-test.txt.acmi", text)
    data = archive.read_bytes()
    archive.write_bytes(data[:-22])          # no end-of-central-directory record yet
    Path(source).unlink()

    store = StubStore()
    result = asyncio.run(sync(store, str(root), node_name="node-1", server_name="S",
                              unreadable={}, now=time.time() + 10_000))

    assert (result.scanned, result.written, result.failed) == (1, 1, 0)
    assert [aircraft.pilot for aircraft in store.aircraft_for(root, "in-progress.zip.acmi")] == \
        ["Pilot01", "Pilot02", "Player#001-03", "Pilot07"]


def test_a_plain_acmi_still_being_written_is_indexed_too(tmp_path):
    """The uncompressed export has no zip directory to wait for; its tail is simply cut mid-property."""
    root = tmp_path / "exports"
    root.mkdir(parents=True, exist_ok=True)
    source = write_acmi(root / "source.acmi")
    text = Path(source).read_text(encoding="utf-8-sig")
    Path(source).unlink()
    (root / "live.txt.acmi").write_text(
        text + "#5\n4d02,T=1.5|2.5|3.5,AG", encoding="utf-8")

    store = StubStore()
    result = asyncio.run(sync(store, str(root), node_name="node-1", server_name="S",
                              unreadable={}, now=time.time() + 10_000))

    assert (result.scanned, result.written, result.failed) == (1, 1, 0)
    assert [aircraft.pilot for aircraft in store.aircraft_for(root, "live.txt.acmi")] == \
        ["Pilot01", "Pilot02", "Player#001-03", "Pilot07"]


# --------------------------------------------------------------------------- the two storage modes
#
# Tacview writes a mission either as ONE file for the whole server (``tacviewMultiplayerFlightsAsHost``
# 1) or as ONE FILE PER PLAYER (mode 2), where each file holds that pilot's aircraft alone. Both modes
# land in the same export directory — possibly in a subdirectory of it — so a pass must treat every
# file as its own recording and never assume a directory holds one file per mission.

ONE_PILOT = """\
#0
1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot={pilot},Group=Red
#1
1,T=1|2|3|4|5|6
#9
-1
"""


def test_one_file_per_server_and_one_file_per_player_are_both_indexed(tmp_path):
    root = tmp_path / "exports"
    (root / "Pilot02").mkdir(parents=True)
    write_acmi(root / "Tacview-20260101-DCS-Host-mission.acmi")            # the whole server
    write_acmi(root / "Tacview-20260101-DCS-Client-Pilot01.acmi",
               body=ONE_PILOT.format(pilot="Pilot01"))
    write_acmi(root / "Pilot02" / "Tacview-20260101-DCS-Client-Pilot02.acmi",
               body=ONE_PILOT.format(pilot="Pilot02"))

    store = StubStore()
    result = asyncio.run(sync(store, str(root), node_name="node-1", server_name="S",
                              unreadable={}, now=time.time() + 10_000))

    assert (result.scanned, result.written, result.failed) == (3, 3, 0)
    whole = store.aircraft_for(root, "Tacview-20260101-DCS-Host-mission.acmi")
    assert [aircraft.pilot for aircraft in whole] == \
        ["Pilot01", "Pilot02", "Player#001-03", "Pilot07"]
    for pilot in ("Pilot01", "Pilot02"):
        path = (f"Tacview-20260101-DCS-Client-{pilot}.acmi" if pilot == "Pilot01"
                else f"{pilot}/Tacview-20260101-DCS-Client-{pilot}.acmi")
        alone = store.aircraft_for(root, path)
        assert [aircraft.pilot for aircraft in alone] == [pilot], \
            "a per-player file carries that player alone"


def test_the_store_double_covers_the_whole_product_protocol():
    """Every call ``Store`` declares must exist on ``StubStore``; a new one reds here, by name.

    The double is hand-written because it records calls, so the protocol is its contract. Without
    this census a method added to the product surfaces as a wave of unrelated failures inside the
    pass (an ``AttributeError`` from deep in the sync), not as "the double is one method behind".
    """
    from services.tacview.service import Store

    missing = sorted(name for name in dir(Store)
                     if not name.startswith("_") and not hasattr(StubStore, name))
    assert not missing, f"StubStore is missing {missing} — the product's Store grew"


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# Checkpoint backfill: a library indexed before the feature existed


#: A recording that ends at 30 s, well inside the first one-minute checkpoint interval.
SHORT_BODY = """\
#0
1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Pilot01,Group=Red
#30
1,T=1|2|3|4|5|6
"""


class CheckpointReader:
    """A reader that stores the pass's checkpoints the way the real read does, and counts reads."""

    def __init__(self, minutes: int = 1):
        self.minutes = minutes
        self.paths: list[str] = []

    def __call__(self, info, root):
        self.paths.append(info.path)
        return read_recording(info, root, checkpoint_minutes=self.minutes)


def _pre_feature_corpus(root: Path, count: int = 3) -> StubStore:
    """``count`` unchanged recordings already indexed, carrying no checkpoint (the layout of a
    library indexed before the feature existed)."""
    root.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        write_acmi(root / f"{index}.acmi")
    store = StubStore()
    result = asyncio.run(sync(store, str(root), node_name="n1", server_name="S"))
    assert (result.written, result.checkpoints) == (count, 0)
    assert [store.checkpoints[("n1", str(root), f"{index}.acmi")]
            for index in range(count)] == [[] for _ in range(count)]
    return store


def test_a_recording_without_a_checkpoint_is_read_exactly_once_then_skipped(tmp_path):
    """The whole pre-feature corpus gains its checkpoint set from ONE re-read per recording: the
    read stores the checkpoints, so the very next pass finds them complete and skips the file.

    The CONTROL is that the rows do not change identity: same ids, same paths, nothing removed.
    """
    root = tmp_path / "exports"
    store = _pre_feature_corpus(root)
    ids = dict(store._ids)

    backfill = CheckpointReader()
    first = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                             checkpoint_minutes=1, read=backfill))
    assert sorted(backfill.paths) == ["0.acmi", "1.acmi", "2.acmi"], "each file read once"
    assert (first.written, first.checkpoints) == (3, 3)
    assert [len(store.checkpoints[("n1", str(root), f"{index}.acmi")])
            for index in range(3)] == [2, 2, 2], "the read stored their checkpoints"

    again = CheckpointReader()
    second = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                              checkpoint_minutes=1, read=again))
    assert again.paths == [], "the second pass reads nothing"
    assert (second.written, second.checkpoints, second.removed) == (0, 0, 0)
    assert store._ids == ids, "the rows did not change identity"
    assert store.paths(node="n1") == [(str(root), "0.acmi"), (str(root), "1.acmi"),
                                      (str(root), "2.acmi")]


def test_a_recording_that_already_carries_checkpoints_is_never_read_again(tmp_path):
    """Only a recording WITH no checkpoint is a backfill candidate."""
    root = tmp_path / "exports"
    root.mkdir()
    write_acmi(root / "one.acmi")
    store = StubStore()

    fresh = CheckpointReader()
    first = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                             checkpoint_minutes=1, read=fresh))
    assert (first.written, first.checkpoints) == (1, 1)
    assert store.checkpoints[("n1", str(root), "one.acmi")] != []

    reader = CheckpointReader()
    second = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                              checkpoint_minutes=1, read=reader))
    assert reader.paths == [], "a recording that carries checkpoints is not a candidate"
    assert (second.written, second.checkpoints) == (0, 0)


def test_a_missing_checkpoint_table_reads_nothing_a_second_time(tmp_path):
    """An install that never migrated has no place to store a checkpoint: the pass reads nothing
    for a backfill it cannot complete, and writes nothing."""
    root = tmp_path / "exports"
    store = _pre_feature_corpus(root)
    store.checkpoint_table = False
    writes = list(store.writes)

    reader = CheckpointReader()
    result = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                              checkpoint_minutes=1, read=reader))
    assert store.uncheckpointed_calls, "the pass asked, and the missing table answered nothing"
    assert reader.paths == []
    assert (result.written, result.checkpoints, result.removed) == (0, 0, 0)
    assert store.writes == writes


def test_checkpoint_minutes_zero_backfills_nothing(tmp_path):
    """An instance that records no checkpoint must not pay a pass over its library for no row: the
    store is never even asked which recordings carry none."""
    root = tmp_path / "exports"
    store = _pre_feature_corpus(root)

    reader = CheckpointReader()
    result = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                              checkpoint_minutes=0, read=reader))
    assert store.uncheckpointed_calls == [], "the feature off asks nothing"
    assert reader.paths == []
    assert (result.written, result.checkpoints) == (0, 0)


def test_a_recording_shorter_than_one_interval_is_not_a_backfill_candidate(tmp_path):
    """A recording that ends before the first boundary can carry no checkpoint however often it is
    read: re-reading it would be a read per pass for ever."""
    root = tmp_path / "exports"
    root.mkdir()
    write_acmi(root / "short.acmi", body=SHORT_BODY)
    store = StubStore()
    assert asyncio.run(sync(store, str(root), node_name="n1", server_name="S")).written == 1
    assert store.row(root, "short.acmi", node="n1").duration == 30

    reader = CheckpointReader(minutes=1)
    result = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                              checkpoint_minutes=1, read=reader))
    assert reader.paths == [], "30 s of frames never reaches a 60 s boundary"
    assert (result.written, result.checkpoints) == (0, 0)


class SleepingReader(CheckpointReader):
    """A checkpoint reader that spends wall time the way a real parse does."""

    def __init__(self, minutes: int = 1, pause: float = 0.001):
        super().__init__(minutes)
        self.pause = pause

    def __call__(self, info, root):
        time.sleep(self.pause)
        return super().__call__(info, root)


def test_a_backfill_pass_stops_at_its_own_budget_and_defers_the_rest(tmp_path, monkeypatch):
    """The re-read of a corpus is capped by the backfill budget, far below the pass's own: the pass
    stops there and the next tick continues, and no file of the corpus is read twice."""
    root = tmp_path / "exports"
    store = _pre_feature_corpus(root, count=6)
    monkeypatch.setattr(tacview_service, "time", _SpentClock())
    monkeypatch.setattr(tacview_service, "BACKFILL_BUDGET", 1e-6)

    reader = SleepingReader()
    result = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                              checkpoint_minutes=1, read=reader))
    assert (result.written, result.deferred, result.pending) == (1, 5, 0)
    assert result.truncated

    passes = 1
    covered = result.written
    while result.truncated and passes < 10:
        result = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                                  checkpoint_minutes=1, read=reader))
        covered += result.written
        passes += 1

    assert (covered, passes, result.deferred, result.pending) == (6, 6, 0, 0)
    assert sorted(reader.paths) == [f"{index}.acmi" for index in range(6)], \
        "each file of the corpus was read exactly once across the slices"


def test_the_backfill_cap_never_caps_a_new_or_changed_file(tmp_path, monkeypatch):
    """The CONTROL: a backfill budget any re-index read blows does not bound the files the pass
    reads because they are new or changed — those keep the pass's general budget."""
    root = tmp_path / "exports"
    root.mkdir()
    for index in range(3):
        write_acmi(root / f"new{index}.acmi")
    store = StubStore()
    monkeypatch.setattr(tacview_service, "time", _SpentClock())
    monkeypatch.setattr(tacview_service, "BACKFILL_BUDGET", 1e-9)

    result = asyncio.run(sync(store, str(root), node_name="n1", server_name="S",
                              checkpoint_minutes=1, budget=1e9))

    assert (result.scanned, result.written, result.deferred, result.pending) == (3, 3, 0, 0)


def test_the_pause_is_awaited_between_two_backfill_reads_and_not_for_a_new_file(tmp_path, monkeypatch):
    """The yield is for the event loop, between two consecutive re-index reads: a pass over the whole
    corpus pays it once per pair, and a new or changed read pays none."""
    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *args, **kwargs):
        slept.append(delay)
        return await real_sleep(0)

    monkeypatch.setattr(tacview_service.asyncio, "sleep", fake_sleep)

    corpus = tmp_path / "corpus"
    store = _pre_feature_corpus(corpus, count=3)
    asyncio.run(sync(store, str(corpus), node_name="n1", server_name="S",
                     checkpoint_minutes=1, read=CheckpointReader()))

    assert slept == [tacview_service.BACKFILL_PAUSE] * 2, \
        "three re-index reads yield between the pairs, never before the first"

    # a new file read between two re-index reads breaks the run: the pass pays no pause at all
    mixed = tmp_path / "mixed"
    mixed.mkdir()
    for name in ("a.acmi", "b.acmi", "c.acmi"):
        write_acmi(mixed / name)
    mixed_store = StubStore()
    asyncio.run(sync(mixed_store, str(mixed), node_name="n1", server_name="S"))
    write_acmi(mixed / "b.acmi", body=SHORT_BODY)          # the middle one changed
    slept.clear()

    result = asyncio.run(sync(mixed_store, str(mixed), node_name="n1", server_name="S",
                              checkpoint_minutes=1, read=CheckpointReader()))

    assert result.written == 3, "both re-indexed files and the changed one were read"
    assert slept == [], "a new/changed read pays no pause, and neither does the re-index read it breaks"


def test_the_pass_line_names_the_deferred_reindex_count(config_dir, caplog):
    """A pass that stopped at the backfill budget says so once, so a throttled backfill reads as
    throttling and never as an index that is stuck."""
    service = _service(config_dir, {}, {}, FakeConnection())
    service._first_seen.add("/exports")
    caplog.set_level(logging.INFO, logger="services.tacview.service")

    service._report(Root(path="/exports", server_name=None, minutes=5, checkpoint_minutes=5),
                    SyncResult(scanned=6, written=2, checkpoints=1, deferred=4))

    assert [record.getMessage() for record in caplog.records] == [
        "Tacview index for /exports: 2 written, 0 removed, 0 failed.",
        "Tacview index: checkpoints stored for 1 recording(s) under /exports.",
        "Tacview index: deferred 4 re-index(es) under /exports - "
        "the checkpoint backfill continues on the next pass.",
    ]


@pytest.mark.asyncio
async def test_the_store_asks_only_for_recordings_long_enough_to_carry_a_checkpoint():
    """The backfill read itself: the statement names this root, one checkpoint interval, and only the
    recordings whose checkpoint set is empty; a database without the table answers nothing after ONE
    probe instead of raising."""
    from services.tacview.service import IndexStore

    conn = FakeConnection(uncheckpointed_rows=[("old.acmi",), ("older.zip.acmi",)])
    assert await IndexStore(conn).uncheckpointed("node-1", "/exports", 300.0) == \
        ["old.acmi", "older.zip.acmi"]
    statement, params = conn.calls[-1]
    assert statement.startswith("SELECT r.path FROM tacview_recordings r")
    assert "NOT EXISTS (SELECT 1 FROM tacview_checkpoints" in statement
    assert "r.node_name = %s AND r.root = %s" in statement
    assert "r.duration >= %s" in statement
    assert params == ("node-1", "/exports", 300.0)

    missing = FakeConnection(checkpoints=False)
    assert await IndexStore(missing).uncheckpointed("node-1", "/exports", 300.0) == []
    assert len(missing.calls) == 1, "one probe, and the statement is never sent"


def test_a_pass_that_stored_checkpoints_says_so_in_one_line(config_dir, caplog):
    """ONE INFO line per pass carrying the count — never one line per recording."""
    service = _service(config_dir, {}, {}, FakeConnection())
    service._first_seen.add("/exports")
    caplog.set_level(logging.INFO, logger="services.tacview.service")

    service._report(Root(path="/exports", server_name=None, minutes=5, checkpoint_minutes=5),
                    SyncResult(scanned=6, written=3, checkpoints=3))

    assert [record.getMessage() for record in caplog.records] == [
        "Tacview index for /exports: 3 written, 0 removed, 0 failed.",
        "Tacview index: checkpoints stored for 3 recording(s) under /exports.",
    ]


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 9. The migration gate: nothing is scanned before the plugin that owns the tables has migrated
#
# The service reads tables the Tacview plugin creates, and the plugin writes its ``plugins`` row
# LAST, after the whole update file: an equal row is a complete schema. A service that scans before
# that runs its pass against a half-migrated database and takes the lock the migration is waiting
# for. The gate lives in ``Service.plugin_ready`` and the tick asks it on every pass.

REPO = Path(__file__).resolve().parents[1]


def test_the_declared_version_is_the_plugins_own_file():
    """The gate answers from ``plugins/<name>/version.py`` — the file, not the imported module."""
    assigned = [line for line in (REPO / "plugins" / "tacview" / "version.py")
                .read_text(encoding="utf-8").splitlines() if line.strip().startswith("__version__")]
    assert len(assigned) == 1, "a plugin's version.py carries exactly one __version__"
    expected = assigned[0].split("=", 1)[1].strip().strip("'\"")
    assert declared_version("tacview") == expected
    assert re.fullmatch(r"\d+\.\d+", expected), f"not a plugin version: {expected}"


def test_an_unknown_plugin_declares_no_version():
    assert declared_version("no-such-plugin-in-this-repo") is None


def test_the_declared_version_is_read_once_per_name(monkeypatch):
    """One regex per name: the file is not read again once it has answered."""
    assert declared_version("tacview")

    def read_again(self, *args, **kwargs):
        raise AssertionError("version.py was read again instead of answering from the cache")

    monkeypatch.setattr(Path, "read_text", read_again)
    assert declared_version("tacview")


@pytest.mark.asyncio
async def test_the_gate_is_open_only_when_the_row_matches_the_declared_version(config_dir):
    """Equal = migrated. No row, or any other version, = not yet."""
    assert await _service(config_dir, {}, {}, FakeConnection()).plugin_ready() is True
    # "0.0" is a database that never migrated; the gate names no version of its own
    assert await _service(config_dir, {}, {},
                          FakeConnection(plugin_version="0.0")).plugin_ready() is False
    assert await _service(config_dir, {}, {},
                          FakeConnection(plugin_version=None)).plugin_ready() is False


@pytest.mark.asyncio
async def test_a_service_with_no_plugin_bound_has_nothing_to_wait_for(config_dir, monkeypatch):
    """The control: without a binding the gate is open even for a database with no row at all."""
    from core.services.registry import ServiceRegistry

    monkeypatch.delitem(ServiceRegistry._plugins, TacviewService)
    service = _service(config_dir, {}, {}, FakeConnection(plugin_version=None))
    assert await service.plugin_ready() is True


@pytest.mark.asyncio
async def test_a_tick_while_the_plugin_migrates_scans_nothing_and_says_so_once(tmp_path, caplog):
    """The row is not there yet: no pass, no deadline, and ONE DEBUG line naming both versions —
    so an index that is only waiting never looks like an index that is broken."""
    root = tmp_path / "Tacview"
    write_acmi(root / "one.acmi")
    conn = FakeConnection(plugin_version=None)
    service = _service(tmp_path, {"node-1": {"one": {"index": {"minutes": 5}}}},
                       {"one": StubInstance("one", _acmi_export(root))}, conn=conn)

    with caplog.at_level(logging.DEBUG, logger=tacview_service.__name__):
        await service.tick()
        await service.tick()

    assert [call for call in conn.calls if "INSERT INTO tacview_recordings" in call[0]] == []
    assert [call for call in conn.calls if call[0].startswith("SELECT path, size, mtime")] == []
    assert service._next_due == {}, "a waiting tick sets no deadline: the first pass starts at once"
    waiting = [record for record in caplog.records
               if "waiting for the tacview plugin" in record.getMessage()]
    assert len(waiting) == 1, [record.getMessage() for record in waiting]
    line = waiting[0].getMessage()
    assert declared_version("tacview") in line and "no row" in line


@pytest.mark.asyncio
async def test_the_next_tick_scans_when_the_migration_has_committed(tmp_path):
    """The gate is asked again on every tick, so a migration that commits between two of them is
    acted on without a restart."""
    root = tmp_path / "Tacview"
    write_acmi(root / "one.acmi")
    conn = FakeConnection(plugin_version=None)
    service = _service(tmp_path, {"node-1": {"one": {"index": {"minutes": 5}}}},
                       {"one": StubInstance("one", _acmi_export(root))}, conn=conn)

    await service.tick()
    assert [call for call in conn.calls if "INSERT INTO tacview_recordings" in call[0]] == []

    conn.plugin_version = declared_version("tacview")           # the migration committed
    await service.tick()

    assert len([call for call in conn.calls if "INSERT INTO tacview_recordings" in call[0]]) == 1
    assert service._next_due[str(root)] - time.monotonic() > 4 * 60
    assert service._waiting_logged is False, "the wait is over, so a later one is said again"


@pytest.mark.asyncio
async def test_a_service_with_no_plugin_binding_still_scans_on_the_first_tick(tmp_path, monkeypatch):
    """The control end to end: nothing bound, so the very first tick indexes — even though the
    database carries no ``plugins`` row at all."""
    from core.services.registry import ServiceRegistry

    root = tmp_path / "Tacview"
    write_acmi(root / "one.acmi")
    conn = FakeConnection(plugin_version=None)
    service = _service(tmp_path, {"node-1": {"one": {"index": {"minutes": 5}}}},
                       {"one": StubInstance("one", _acmi_export(root))}, conn=conn)
    monkeypatch.delitem(ServiceRegistry._plugins, TacviewService)

    await service.tick()

    assert len([call for call in conn.calls if "INSERT INTO tacview_recordings" in call[0]]) == 1
    assert service._next_due[str(root)] - time.monotonic() > 4 * 60

