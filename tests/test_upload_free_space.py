"""The destination drive's free space: the read every upload surface shows, and the pre-write refusal.

Three things are pinned here, each at the layer that owns it:

* the NODE PRIMITIVE ``Node.disk_space`` (and the label/measure helpers beside
  ``core.utils.os.get_drive_space``): measured on the nearest EXISTING ancestor, ``(0, 0)`` — never
  an exception — when nothing can be measured;
* the READS that carry the figure (``list_missions``, the music service's ``read_library``) and the
  rule that a node which cannot answer yields ``None`` instead of failing the page;
* the REFUSALS (``upload_mission``, ``MusicService.save_track``) that stop an upload which cannot fit
  BEFORE a byte is staged or written, plus their control cases (an upload that fits still goes
  through).

The two SURFACES are pinned in ``test_upload_free_space_render.py``, through the real console app.
"""
from __future__ import annotations

import asyncio
import os

import pytest

import plugins.mission.actions as mission_actions
from core.actions import TRANSPORT_DISCORD
from core.const import DEFAULT_TAG
from core.data.impl import nodeimpl as nodeimpl_module
from core.data.impl.nodeimpl import NodeImpl
from core.utils.os import disk_root, disk_usage, drive_label

# the mission-file suite's own doubles, reused so both files drive ONE shape of server
from test_mission_seam import (  # noqa: F401 - fixtures ``actions`` and ``fake_url`` ride along
    MISSIONS,
    ServerDouble,
    actions,
    fake_url,
    run,
)
from services.music import service as service_module
from services.music.service import (  # noqa: F401 - fixtures ride along
    TRACK_NO_SPACE,
    TRACK_OK,
    TRACK_UPLOAD_MARGIN_BYTES,
    MusicService,
)
from test_music_upload import TRACK_BYTES, UPLOAD, _Node, library, service  # noqa: F401

GIB = 1024 ** 3
TRAINING = os.path.join(MISSIONS, "Training.miz")


# ─────────────────────────────────────────────────────────────── 1. the node primitive

def test_disk_root_is_the_nearest_existing_ancestor(tmp_path):
    existing = tmp_path / "music"
    existing.mkdir()
    assert disk_root(str(existing)) == str(existing)
    missing = existing / "deep" / "deeper"
    assert disk_root(str(missing)) == str(existing), "a path the write has not created yet"


def test_disk_root_answers_empty_for_a_path_with_no_existing_ancestor(monkeypatch):
    import pathlib

    monkeypatch.setattr(pathlib.Path, "exists", lambda self: False)
    assert disk_root("/no/such/place") == ""
    assert disk_root("") == ""


def test_drive_label_reads_a_windows_drive_from_the_path_itself():
    """A path on another node is labelled as THAT node would label it — no filesystem access."""
    assert drive_label("D:\\Missions") == "D:"
    assert drive_label("c:/missions") == "c:"
    assert drive_label("\\\\host\\share\\missions") == "\\\\host\\share"


def test_drive_label_reads_a_posix_mount_point(tmp_path):
    label = drive_label(str(tmp_path))
    # a mount point on POSIX, the drive root (`C:`) on Windows — never a sub-directory of either
    assert label == os.sep or os.path.ismount(label) or (len(label) == 2 and label[1] == ":"), label
    assert os.path.abspath(str(tmp_path)).startswith(label)


def test_disk_usage_measures_the_filesystem_holding_a_missing_directory(tmp_path):
    existing = tmp_path / "missions"
    existing.mkdir()
    figure = disk_usage(str(existing / "nope" / "deeper"))
    assert figure is not None
    assert figure["total"] > 0
    assert 0 <= figure["free"] <= figure["total"]


def test_disk_usage_is_none_when_nothing_can_be_measured(monkeypatch):
    import core.utils.os as os_module

    assert disk_usage("") is None
    monkeypatch.setattr(os_module, "get_drive_space", lambda directory: (0, 0))
    assert disk_usage(str(__file__)) is None


@pytest.mark.asyncio
async def test_disk_space_measures_an_existing_directory(tmp_path):
    node = NodeImpl.__new__(NodeImpl)          # the body under test touches no instance state
    total, free = await node.disk_space(str(tmp_path))
    assert total > 0
    assert 0 <= free <= total


@pytest.mark.asyncio
async def test_disk_space_walks_up_to_the_nearest_existing_parent(tmp_path):
    node = NodeImpl.__new__(NodeImpl)
    existing = tmp_path / "missions"
    existing.mkdir()
    assert await node.disk_space(str(existing / "a" / "b")) == await node.disk_space(str(existing))


@pytest.mark.asyncio
async def test_disk_space_is_zero_and_zero_when_nothing_can_be_measured(monkeypatch):
    node = NodeImpl.__new__(NodeImpl)
    assert await node.disk_space("") == (0, 0)

    def explode(directory):
        raise OSError("no such drive")

    monkeypatch.setattr(nodeimpl_module, "get_drive_space", explode)
    assert await node.disk_space(str(__file__)) == (0, 0)


# ─────────────────────────────────────────────────────────────── 2. the reads

def _node_reporting(server, total, free):
    """Give *server*'s node the primitive, answering one figure."""

    async def disk_space(path):
        return total, free

    server.node.disk_space = disk_space
    return server


@pytest.mark.asyncio
async def test_list_missions_carries_the_destination_drives_figure(actions):
    server = ServerDouble(files=[(TRAINING, TRAINING)], configured=[TRAINING])
    server.node.list_files = [TRAINING]
    _node_reporting(server, 500 * GIB, 120 * GIB)

    result = await run(actions, "list_missions", server)

    assert result.success is True
    assert result.data["disk"]["free"] == 120 * GIB
    assert result.data["disk"]["total"] == 500 * GIB
    assert result.data["disk"]["drive"], "the figure names the drive it was measured on"


@pytest.mark.asyncio
async def test_list_missions_answers_no_figure_when_the_node_cannot_measure(actions):
    server = ServerDouble()

    async def disk_space(path):
        raise RuntimeError("this node cannot answer")

    server.node.disk_space = disk_space
    result = await run(actions, "list_missions", server)

    assert result.success is True, "a drive that cannot be measured never fails the list"
    assert result.data["disk"] is None


@pytest.mark.asyncio
async def test_list_missions_answers_no_figure_for_a_node_without_the_primitive(actions):
    """An agent that predates the primitive answers nothing — and the page still renders."""
    server = ServerDouble()                   # the seam's node double has no ``disk_space``
    result = await run(actions, "list_missions", server)
    assert result.success is True
    assert result.data["disk"] is None


# ─────────────────────────────────────────────────── 3. upload_mission's pre-write gate

MARGIN = mission_actions.MISSION_UPLOAD_MARGIN_BYTES


@pytest.mark.asyncio
async def test_an_upload_that_cannot_fit_is_refused_before_anything_is_staged(actions):
    server = ServerDouble()
    _node_reporting(server, 10 * GIB, len(b"X") + MARGIN - 1)

    result = await run(actions, "upload_mission", server, name="Big.miz", source=b"X")

    assert result.success is False
    assert "free" in result.message and "headroom" in result.message
    assert server.node.staged == [], "nothing may be staged for an upload that cannot fit"
    assert server.uploads == [], "the ONE writer was never reached"
    assert server.node.table.count == 0


@pytest.mark.asyncio
async def test_an_upload_that_fits_still_goes_through(actions):
    """CONTROL: exactly enough room (size + margin) is accepted."""
    server = ServerDouble()
    _node_reporting(server, 10 * GIB, len(b"X") + MARGIN)

    result = await run(actions, "upload_mission", server, name="Fits.miz", source=b"X")

    assert result.success is True
    assert server.uploads == [("Fits.miz", 1, False)]


@pytest.mark.asyncio
async def test_an_unmeasurable_drive_refuses_nothing(actions):
    """CONTROL: no figure means no refusal — the write is attempted as it always was."""
    server = ServerDouble()
    result = await run(actions, "upload_mission", server, name="Any.miz", source=b"X")
    assert result.success is True


@pytest.mark.asyncio
async def test_a_url_source_is_refused_when_the_drive_has_no_room_left(actions, fake_url):
    """The transfer is capped at the room the drive has, so it never starts when there is none."""
    fake_url([b"URL", b"BYTES"])
    server = ServerDouble()
    _node_reporting(server, 10 * GIB, MARGIN)

    result = await run(actions, "upload_mission", server, name="Url.miz",
                       source="https://cdn.example/mission.miz", transport=TRANSPORT_DISCORD)

    assert result.success is False
    assert "free" in result.message
    assert server.node.staged == []
    assert server.uploads == []


@pytest.mark.asyncio
async def test_a_url_source_that_outgrows_the_free_space_is_refused_whole(actions, fake_url):
    fake_url([b"x" * 4, b"x" * 4])
    server = ServerDouble()
    _node_reporting(server, 10 * GIB, MARGIN + 5)

    result = await run(actions, "upload_mission", server, name="Url.miz",
                       source="https://cdn.example/mission.miz", transport=TRANSPORT_DISCORD)

    assert result.success is False
    assert "free" in result.message
    assert server.node.staged == [], "the over-cap fetch stages nothing"
    assert server.uploads == []


@pytest.mark.asyncio
async def test_a_url_source_that_fits_is_still_fetched_and_staged(actions, fake_url):
    """CONTROL: a drive with room fetches the source and stages it as before."""
    fake_url([b"URL", b"BYTES"])
    server = ServerDouble()
    _node_reporting(server, 10 * GIB, 2 * GIB)

    result = await run(actions, "upload_mission", server, name="Url.miz",
                       source="https://cdn.example/mission.miz", transport=TRANSPORT_DISCORD)

    assert result.success is True
    assert server.uploads == [("Url.miz", 1, False)]


# ───────────────────────────────────────────────── 4. the music service's pre-write gate

class _Cursor:
    def __init__(self, row):
        self._row = row

    async def fetchone(self):
        return self._row


class _Conn:
    def __init__(self, row):
        self._row = row

    async def execute(self, sql, params=None):
        return _Cursor(self._row)


class _ConnCtx:
    def __init__(self, row):
        self._row = row

    async def __aenter__(self):
        return _Conn(self._row)

    async def __aexit__(self, *exc):
        return False


class _SizePool:
    """The minimum of a pool that answers one staged row's byte length."""

    def __init__(self, size):
        self._size = size

    def connection(self):
        return _ConnCtx((self._size,))


def _with_staged_size(built, size):
    built.apool = _SizePool(size)
    return built


def _should_receive_track(built, node):
    """Drive the shipped ``save_track`` body (the local half of its ``@proxy`` wrapper)."""
    return asyncio.run(built.save_track(node, "jungle", UPLOAD, 7))


def test_a_track_that_cannot_fit_is_refused_before_it_is_written(library, monkeypatch):
    node = _Node(staged={7: TRACK_BYTES})
    built = _with_staged_size(service(library, node), len(TRACK_BYTES))
    monkeypatch.setattr(service_module, "disk_usage",
                        lambda path: {"drive": "D:", "free": len(TRACK_BYTES)
                                      + TRACK_UPLOAD_MARGIN_BYTES - 1, "total": 10 * GIB})

    answer = _should_receive_track(built, node)

    assert answer["status"] == TRACK_NO_SPACE, answer
    assert answer["drive"] == "D:"
    assert answer["free"] < len(TRACK_BYTES) + TRACK_UPLOAD_MARGIN_BYTES
    assert node.attempts == [], "the writer was never reached"
    assert not (library / "jungle" / UPLOAD).exists()


def test_a_track_that_fits_is_still_written(library, monkeypatch):
    """CONTROL: exactly enough room (size + margin) is written as before."""
    node = _Node(staged={7: TRACK_BYTES})
    built = _with_staged_size(service(library, node), len(TRACK_BYTES))
    monkeypatch.setattr(service_module, "disk_usage",
                        lambda path: {"drive": "D:", "free": len(TRACK_BYTES)
                                      + TRACK_UPLOAD_MARGIN_BYTES, "total": 10 * GIB})

    answer = _should_receive_track(built, node)

    assert answer["status"] == TRACK_OK, answer
    assert (library / "jungle" / UPLOAD).read_bytes() == TRACK_BYTES


def test_an_unreadable_staged_row_refuses_nothing(library, monkeypatch):
    """CONTROL: a row this process cannot measure is written as it always was."""
    node = _Node(staged={7: TRACK_BYTES})
    built = service(library, node)             # its pool is None: nothing can be measured
    monkeypatch.setattr(service_module, "disk_usage",
                        lambda path: {"drive": "D:", "free": 0, "total": 10 * GIB})

    answer = _should_receive_track(built, node)

    assert answer["status"] == TRACK_OK, answer


def test_the_library_read_carries_the_figure_on_every_call(library, monkeypatch):
    node = _Node(staged={})
    built = service(library, node)
    monkeypatch.setattr(service_module, "disk_usage",
                        lambda path: {"drive": "D:", "free": 5 * GIB, "total": 9 * GIB})

    first = asyncio.run(built.read_library(node))
    second = asyncio.run(built.read_library(node))

    assert first["disk"] == {"drive": "D:", "free": 5 * GIB, "total": 9 * GIB}
    assert second["disk"] == first["disk"], "measured per call, never cached with the tree"


def test_the_library_read_answers_no_figure_without_a_music_directory(library):
    node = _Node(staged={})
    built = service(library, node)
    built.locals[DEFAULT_TAG].pop("music_dir")

    assert built._disk_figure() is None
