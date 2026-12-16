"""The two waits of the streamed Tacview transfer, and the queue standing in front of them.

WHAT THIS SUITE PINS
--------------------
* a response that takes ONE piece and then stops reading costs the worker at most
  ``STREAM_STALL_TIMEOUT``: the worker unwinds by itself and its clip slot comes back, with no
  close, no cancellation and no other side of the hand-off doing it for it;
* a transfer that finds every slot taken by such a stream is refused with ``TransferBusy`` inside
  ``SLOT_WAIT_TIMEOUT`` instead of parking on the semaphore for the life of the process;
* that refusal is a DIAGNOSIS: it names what held the slots — the recording and how much of it had
  reached a response — and it never fires while those holders are still handing pieces over, only
  when nothing moved for ``SLOT_WAIT_TIMEOUT`` or the waiter's total wait passed ``SLOT_WAIT_CEILING``;
* a slot is one trimming thread (``CLIP_LIMIT == ACMI_WORKERS``), so no transfer ever holds one
  while it is merely queued;
* past ``TRANSFER_QUEUE_LIMIT`` transfers already waiting, one more is refused AT ONCE — before it
  joins the wait, not after it;
* the control: an ordinary transfer drains every piece, its task ends and the slot count is back at
  ``CLIP_LIMIT``, including when the transfer is cancelled mid-flight;
* the answer surfaces tell BUSY from ABSENT: the replay page's download route answers a plain-text
  503 with ``Retry-After`` for ``TransferBusy`` and keeps its 404 for ``FlightUnavailable``;
* a clip whose start lies past the recording's own catalogue span answers that same 404 before a
  single read, a NULL-or-0 span never refuses a download, and a plain recording without a span is
  still decided by the head-and-tail probe;
* EVERY body ENDS, whatever the consumer does: a clip and a live recording both finish and their
  iterator returns when it is read slowly, a consumer that pauses past the stall bound and then
  resumes still sees the end, and neither leaves a ``_Streamed._run`` task or a clip slot behind;
* the node window reader ends at the size it read, on a file that is still being written and on one
  that stopped growing.

THE PRODUCERS OF THE FIRST PINS ARE SYNTHETIC — a ``_Streamed`` subclass offering plain byte pieces
from a slow loop — so those pins measure the hand-off and the semaphore, never the trim. The pins
about the two real surfaces read a REAL ACMI through the replay page's own harness. Every bound is
patched to a fraction of a second inside the test that needs it, so the file runs in seconds.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import struct
import time
import zipfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from core.tacview import acmi, transfer
from core.tacview.checkpoint import pack, unpack
from services.webservice import site_pages
from services.webservice.pages import site_replays
from test_webui_site_replays import (  # noqa: F401 - the site harness is imported to be reused
    FLIGHT_OBJECT_ID, FakeNode, _export, _with_flight, asgi_client, build, bus, config_dir,
)
from test_tacview_api_v1 import rows  # noqa: F401 - the v1 harness's own fixture, reused


class Pieces(transfer._Streamed):
    """A producer offering plain byte pieces from a slow loop — the hand-off, without a trim."""

    failure_note = "a test stream"

    def __init__(self, *, count: int = 20, delay: float = 0.01):
        super().__init__()
        self._count = count
        self._delay = delay

    def produce(self) -> None:
        for index in range(self._count):
            if self._delay:
                time.sleep(self._delay)
            if not self.offer(b"piece-%d" % index):
                return


def _bounds(monkeypatch, *, stall: float, slot: float, queue: int) -> None:
    """Shrink the module's three bounds to test scale and start from an empty queue."""
    monkeypatch.setattr(transfer, "STREAM_STALL_TIMEOUT", stall)
    monkeypatch.setattr(transfer, "SLOT_WAIT_TIMEOUT", slot)
    monkeypatch.setattr(transfer, "TRANSFER_QUEUE_LIMIT", queue)
    monkeypatch.setattr(transfer, "_slot_waiters", 0)


async def _until(predicate, timeout: float = 3.0, step: float = 0.01) -> None:
    """Await a predicate becoming true, or fail naming the wait that never ended."""
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "the condition never became true"
        await asyncio.sleep(step)


def _free_slots() -> int:
    """The clip slots nobody holds right now."""
    return transfer.clip_slots()._value


async def _fill_slots(slots) -> None:
    """Take every clip slot, so the surface has nothing free whatever ``CLIP_LIMIT`` is."""
    for _ in range(transfer.CLIP_LIMIT):
        await slots.acquire()


def _empty_slots(slots) -> None:
    """Hand back every slot ``_fill_slots`` took."""
    for _ in range(transfer.CLIP_LIMIT):
        slots.release()


async def _drain(pieces) -> None:
    """Read a held transfer's body to its end, so its producer keeps handing pieces over."""
    async for _piece in pieces:
        pass


# --------------------------------------------------------------------------- pin 1: the hand-off

@pytest.mark.asyncio
async def test_a_response_that_stops_taking_pieces_gives_its_slot_back(monkeypatch):
    """One piece is taken, then nothing more and no close: the STALL bound frees the slot."""
    _bounds(monkeypatch, stall=0.2, slot=0.3, queue=3)
    stream = await Pieces(count=100).start()
    taken = stream.pieces()
    assert await taken.__anext__() == b"piece-0"
    task = stream._task
    assert task is not None and not task.done(), "the worker never started"

    started = time.monotonic()
    await _until(task.done, timeout=2.0)
    elapsed = time.monotonic() - started

    assert elapsed >= transfer.STREAM_STALL_TIMEOUT * 0.9, \
        f"the worker ended after {elapsed:.2f}s — something other than the stall bound ended it"
    assert _free_slots() == transfer.CLIP_LIMIT, "the slot was never handed back"
    assert transfer._slot_waiters == 0

    await taken.aclose()
    assert stream._task is None, "the response's own close left the worker behind"


# --------------------------------------------------------------------------- pin 2: the slot wait

@pytest.mark.asyncio
async def test_a_transfer_is_refused_when_both_slots_stay_taken(monkeypatch):
    """Two stalled downloads hold both slots: the third is refused, and does not hang."""
    _bounds(monkeypatch, stall=10.0, slot=0.2, queue=3)
    held = []
    for _ in range(transfer.CLIP_LIMIT):
        stream = await Pieces(count=100).start()
        taken = stream.pieces()
        assert await taken.__anext__() == b"piece-0"
        held.append(taken)
    assert _free_slots() == 0

    started = time.monotonic()
    # the bound is what the pin measures: a hang must surface as the wait_for timeout, never as a pass
    with pytest.raises(transfer.TransferBusy):
        await asyncio.wait_for(Pieces().open(), timeout=5.0)
    elapsed = time.monotonic() - started

    assert transfer.SLOT_WAIT_TIMEOUT * 0.9 <= elapsed < transfer.SLOT_WAIT_TIMEOUT + 2.0, \
        f"the refusal took {elapsed:.2f}s"
    for taken in held:
        await taken.aclose()
    assert _free_slots() == transfer.CLIP_LIMIT, "a stalled stream kept its slot"


# ------------------------------------------------- pin 2b: what a refusal says, and when it never does

def test_a_slot_is_one_trimming_thread():
    """A slot is never held by a transfer that is only queued: one slot per pool thread."""
    assert transfer.CLIP_LIMIT == transfer.ACMI_WORKERS
    assert transfer.ACMI_POOL._max_workers == transfer.ACMI_WORKERS


@pytest.mark.asyncio
async def test_a_refusal_names_the_holders_and_what_they_handed_over(monkeypatch):
    """The refusal is a diagnosis: which recording held a slot, for how long, with how many bytes."""
    _bounds(monkeypatch, stall=10.0, slot=0.2, queue=3)
    held = []
    for _ in range(transfer.CLIP_LIMIT):
        stream = await Pieces(count=100).start()
        taken = stream.pieces()
        assert await taken.__anext__() == b"piece-0"
        held.append(taken)
    try:
        with pytest.raises(transfer.TransferBusy) as refusal:
            await asyncio.wait_for(Pieces().open(), timeout=5.0)
    finally:
        for taken in held:
            await taken.aclose()

    text = str(refusal.value)
    assert "held by" in text, f"the refusal names nobody: {text}"
    assert "a test stream" in text, f"the refusal does not name the holder: {text}"
    assert "handed over" in text, f"the refusal does not say how far it got: {text}"
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_a_surface_that_keeps_producing_is_waited_on_not_refused(monkeypatch):
    """Holders still handing pieces over keep a waiter alive; only a stuck surface refuses it."""
    _bounds(monkeypatch, stall=10.0, slot=0.2, queue=3)
    held = []
    for _ in range(transfer.CLIP_LIMIT):
        stream = await Pieces(count=4000, delay=0.02).start()
        held.append(asyncio.create_task(_drain(stream.pieces())))
    late = Pieces(count=5)
    try:
        await _until(lambda: transfer._progress > transfer.CLIP_LIMIT)
        marked = transfer._progress
        waiter = asyncio.create_task(late.open())
        # three unproductive windows would be 0.6 s at this bound, so a refusal here means the
        # waiter judged the surface stuck while it was demonstrably still producing
        await asyncio.sleep(0.7)
        assert not waiter.done(), "a waiter was refused while the surface was still producing"
        assert transfer._progress > marked, "the holders stopped producing, so this pin proves nothing"
        assert transfer._slot_waiters == 1

        # one holder ends: its slot comes back and the waiter, which never gave up, gets it
        held[0].cancel()
        await asyncio.gather(held[0], return_exceptions=True)
        await asyncio.wait_for(waiter, timeout=5.0)
        drained = [piece async for piece in late.pieces()]
        assert drained[0] == b"piece-0"
    finally:
        for task in held[1:]:
            task.cancel()
        await asyncio.gather(*held[1:], return_exceptions=True)

    assert transfer._slot_waiters == 0
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_the_total_wait_is_capped_even_while_the_surface_produces(monkeypatch):
    """A clip surface that never empties refuses at ``SLOT_WAIT_CEILING``, never waits for ever."""
    _bounds(monkeypatch, stall=10.0, slot=0.2, queue=3)
    monkeypatch.setattr(transfer, "SLOT_WAIT_CEILING", 0.5)
    held = []
    for _ in range(transfer.CLIP_LIMIT):
        stream = await Pieces(count=4000, delay=0.02).start()
        held.append(asyncio.create_task(_drain(stream.pieces())))
    try:
        await _until(lambda: transfer._progress > transfer.CLIP_LIMIT)
        started = time.monotonic()
        with pytest.raises(transfer.TransferBusy) as refusal:
            await asyncio.wait_for(Pieces().open(), timeout=5.0)
        elapsed = time.monotonic() - started
    finally:
        for task in held:
            task.cancel()
        await asyncio.gather(*held, return_exceptions=True)

    assert 0.4 <= elapsed < 2.0, f"the ceiling answered after {elapsed:.2f}s"
    assert "waited" in str(refusal.value), str(refusal.value)
    assert _free_slots() == transfer.CLIP_LIMIT


# --------------------------------------------------------------------------- pin 3: the queue cap

@pytest.mark.asyncio
async def test_a_full_queue_refuses_a_new_transfer_before_it_waits(monkeypatch):
    """``TRANSFER_QUEUE_LIMIT`` transfers already waiting: the next answer is immediate."""
    _bounds(monkeypatch, stall=10.0, slot=10.0, queue=3)
    slots = transfer.clip_slots()
    for _ in range(transfer.CLIP_LIMIT):
        await slots.acquire()
    waiting = [Pieces() for _ in range(transfer.TRANSFER_QUEUE_LIMIT)]
    pending = [asyncio.create_task(stream.open()) for stream in waiting]
    await _until(lambda: transfer._slot_waiters == transfer.TRANSFER_QUEUE_LIMIT)
    try:
        started = time.monotonic()
        with pytest.raises(transfer.TransferBusy):
            await asyncio.wait_for(Pieces().open(), timeout=5.0)
        elapsed = time.monotonic() - started
        assert elapsed < transfer.SLOT_WAIT_TIMEOUT / 10, \
            f"the refusal took {elapsed:.2f}s — it joined the wait instead of refusing"
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        workers = [stream._task for stream in waiting if stream._task is not None]
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        for _ in range(transfer.CLIP_LIMIT):
            slots.release()

    assert transfer._slot_waiters == 0, "a cancelled wait left the queue counter raised"
    assert _free_slots() == transfer.CLIP_LIMIT


# --------------------------------------------------------------------------- pin 4: the control

@pytest.mark.asyncio
async def test_an_ordinary_transfer_drains_every_piece_and_frees_its_slot(monkeypatch):
    """Nothing stalls: every piece arrives, the worker ends and the slot is back."""
    _bounds(monkeypatch, stall=0.2, slot=0.3, queue=3)
    stream = await Pieces(count=25).start()
    drained = [piece async for piece in stream.pieces()]

    assert drained == [b"piece-%d" % index for index in range(25)]
    assert stream._task is None, "the worker outlived its stream"
    assert _free_slots() == transfer.CLIP_LIMIT
    assert transfer._slot_waiters == 0


@pytest.mark.asyncio
async def test_a_cancelled_transfer_hands_its_slot_back(monkeypatch):
    """A response cancelled mid-flight releases its slot on the way out."""
    _bounds(monkeypatch, stall=10.0, slot=10.0, queue=3)
    stream = await Pieces(count=100).start()
    taken = stream.pieces()
    assert await taken.__anext__() == b"piece-0"
    assert _free_slots() == transfer.CLIP_LIMIT - 1

    stream._task.cancel()
    await asyncio.gather(stream._task, return_exceptions=True)

    assert _free_slots() == transfer.CLIP_LIMIT, "a cancelled transfer kept its slot"
    await taken.aclose()


# --------------------------------------------------------------------------- pin 5: the answers

@pytest.mark.asyncio
async def test_the_download_route_answers_busy_as_503_and_a_missing_clip_as_404(bus, config_dir,
                                                                               tmp_path, monkeypatch):
    """A saturated clip surface is a retry, never the not-found document a missing clip earns."""
    _bounds(monkeypatch, stall=10.0, slot=0.2, queue=3)
    root, _acmi = _export(tmp_path)
    bus.apool.recordings = [_with_flight(root)]
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    app, _ = build(config_dir)
    slots = transfer.clip_slots()
    await _fill_slots(slots)
    try:
        async with asgi_client(app) as http:
            busy = await http.get(f"{site_pages.REPLAYS_PATH}/2/download?"
                                  f"{site_replays.FLIGHT_PARAM}={FLIGHT_OBJECT_ID}")
    finally:
        _empty_slots(slots)

    assert busy.status_code == 503, f"a busy transfer answered {busy.status_code}"
    assert busy.headers["retry-after"] == "30"
    assert busy.headers["content-type"].startswith("text/plain; charset=utf-8")
    assert busy.text == site_replays.BUSY

    # the control beside it: a clip whose window starts past the file's last frame is still a 404
    stale = _with_flight(root)
    stale["aircraft"][0].update({"created_offset": 5000.0, "deleted_offset": 5100.0})
    bus.apool.recordings = [stale]
    async with asgi_client(app) as http:
        missing = await http.get(f"{site_pages.REPLAYS_PATH}/2/download?"
                                 f"{site_replays.FLIGHT_PARAM}={FLIGHT_OBJECT_ID}")
    assert missing.status_code == 404, f"an empty clip answered {missing.status_code}"
    assert site_replays.NOT_FOUND in missing.text


@pytest.mark.asyncio
async def test_the_machine_download_answers_busy_not_absent(monkeypatch, tmp_path, rows):
    """The bytes route of ``/api/v1`` tells a saturated surface from a recording it cannot find."""
    from plugins.tacview import actions as tacview_actions
    from test_tacview_api_v1 import (API_KEY, DOWNLOAD_PATH, PoolDouble, download_answers,
                                     export_with_acmi, mounted)

    _bounds(monkeypatch, stall=10.0, slot=0.2, queue=3)
    pool = PoolDouble(answer=download_answers(export_with_acmi(tmp_path)))
    app = mounted(rows, pool, nodes={"NODE-1": FakeNode()})
    slots = transfer.clip_slots()
    await _fill_slots(slots)
    try:
        async with asgi_client(app) as client:
            busy = await client.get(DOWNLOAD_PATH, params={"flight": FLIGHT_OBJECT_ID},
                                    headers={"X-API-Key": API_KEY})
            missing = await client.get(DOWNLOAD_PATH, params={"flight": 99},
                                       headers={"X-API-Key": API_KEY})
    finally:
        _empty_slots(slots)

    assert busy.status_code == 409, f"a busy transfer answered {busy.status_code}"
    body = busy.json()
    assert body["code"] == tacview_actions.TARGET_BUSY
    assert body["message"] == tacview_actions.TRANSFER_BUSY
    assert busy.headers["retry-after"] == "2"

    # the control: a flight the recording does not carry is still the not-found answer
    assert missing.status_code == 404, f"a refused flight answered {missing.status_code}"
    assert missing.json()["code"] == tacview_actions.NOT_FOUND


# --------------------------------------------------------------------------- pin 6: every body ends

class GrowingNode:
    """A holder whose file a writer keeps appending to, as the recorder does while a flight runs."""

    def __init__(self, data: bytes = b""):
        self.data = bytearray(data)
        #: every window it answered, as ``(offset, size, length)``
        self.reads: list[tuple[int, int, int]] = []

    async def read_file_window(self, path, *, length, offset=None, behind=None):
        data = bytes(self.data)
        size = len(data)
        start = min(int(offset or 0), size)
        window = data[start:start + length]
        self.reads.append((start, size, len(window)))
        return window, size, 0.0


def _open_archive(path: Path, data: bytes, member: str = "live.acmi") -> Path:
    """A zip whose directory is not written yet: the shape DCS leaves while recording."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr(member, data)
    raw = buffer.getvalue()
    local = struct.Struct("<HHHHHIIIHH")
    _v, _f, _m, _t, _d, _c, csize, _u, namelen, extralen = local.unpack(raw[4:4 + local.size])
    path.write_bytes(raw[:4 + local.size + namelen + extralen + csize])
    return path


def _live_runs() -> list:
    """The ``_Streamed._run`` tasks alive right now."""
    return [task for task in asyncio.all_tasks()
            if (getattr(task.get_coro(), "__qualname__", "") or "").endswith("_Streamed._run")]


async def _slowly(prepared, delay: float = 0.005) -> list[bytes]:
    """Read every piece of a transfer, pausing between pieces like a real client on a slow link."""
    pieces = []
    async for piece in prepared.pieces:
        pieces.append(piece)
        await asyncio.sleep(delay)
    return pieces


@pytest.mark.asyncio
async def test_a_clip_read_slowly_finishes_and_leaves_nothing_behind(monkeypatch, tmp_path):
    """The real trim, a client that pauses between pieces: the clip ends and its slot comes back."""
    _bounds(monkeypatch, stall=2.0, slot=1.0, queue=3)
    root, acmi = _export(tmp_path)
    prepared = await transfer.prepare(FakeNode(), str(acmi),
                                     flight=_with_flight(root)["aircraft"][0])
    assert prepared.media_type == transfer.DOWNLOAD_MEDIA_TYPE

    pieces = await asyncio.wait_for(_slowly(prepared), 10.0)

    assert b"".join(pieces).startswith(b"\xef\xbb\xbfFileType=text/acmi/tacview")
    assert not _live_runs(), "the clip's worker outlived its body"
    assert _free_slots() == transfer.CLIP_LIMIT, "the clip's slot was never handed back"
    assert transfer._slot_waiters == 0


@pytest.mark.asyncio
async def test_a_live_recording_read_slowly_finishes_and_leaves_nothing_behind(monkeypatch, tmp_path):
    """The open-archive path, read slowly: the body carries its text and ENDS."""
    _bounds(monkeypatch, stall=2.0, slot=1.0, queue=3)
    root, acmi = _export(tmp_path)
    live = _open_archive(root / "2024-06" / "live.zip.acmi", acmi.read_bytes())
    prepared = await transfer.prepare(FakeNode(), str(live))
    assert prepared.media_type == transfer.LIVE_MEDIA_TYPE, "the open archive did not take the text path"

    pieces = await asyncio.wait_for(_slowly(prepared), 10.0)

    assert b"".join(pieces).lstrip(b"\xef\xbb\xbf").startswith(b"FileType=text/acmi/tacview")
    assert not _live_runs(), "the live recording's worker outlived its body"
    assert _free_slots() == transfer.CLIP_LIMIT
    assert transfer._slot_waiters == 0


@pytest.mark.asyncio
async def test_a_consumer_that_pauses_past_the_stall_bound_still_sees_the_end(monkeypatch):
    """The producer stops at the stall bound; a consumer that resumes must still get the END."""
    _bounds(monkeypatch, stall=0.2, slot=1.0, queue=3)
    stream = await Pieces(count=100).start()
    taken = stream.pieces()
    assert await taken.__anext__() == b"piece-0"

    await asyncio.sleep(transfer.STREAM_STALL_TIMEOUT * 3)      # the publisher gives up meanwhile
    assert stream._stop.is_set(), "the stall bound never fired"

    async def resume():
        return [piece async for piece in taken]

    rest = await asyncio.wait_for(resume(), 2.0)      # a lost sentinel would hang here
    assert rest, "the consumer resumed into an empty body"
    assert _free_slots() == transfer.CLIP_LIMIT
    assert not _live_runs()


@pytest.mark.asyncio
async def test_the_window_reader_ends_at_the_size_it_reads(monkeypatch):
    """A source that grows while it is read still reaches an end; one that stops, ends too."""
    loop = asyncio.get_running_loop()

    growing = GrowingNode(b"x" * 10)
    stop = asyncio.Event()

    async def writer():
        while not stop.is_set():
            growing.data.extend(b"y" * 3)
            await asyncio.sleep(0.002)

    task = asyncio.create_task(writer())
    try:
        windows = await asyncio.wait_for(
            loop.run_in_executor(None, lambda: list(transfer._NodeChunks(growing, "live.txt.acmi",
                                                                        loop, 8))), 10.0)
    finally:
        stop.set()
        await task

    offset, size, length = growing.reads[-1]
    assert offset + length == size, "the reader stopped before the size it was told"
    assert b"".join(windows) == growing.data[:sum(len(window) for window in windows)]
    assert len(windows) < 100, f"the reader chased the writer for {len(windows)} windows"

    static = GrowingNode(b"z" * 30)
    windows = await asyncio.wait_for(
        loop.run_in_executor(None, lambda: list(transfer._NodeChunks(static, "rec.txt.acmi",
                                                                    loop, 8))), 10.0)
    assert b"".join(windows) == b"z" * 30
    assert [length for _offset, _size, length in static.reads] == [8, 8, 8, 6]


# --------------------------------------------------------- pin 7: the status line and the prefix

class SlowSource:
    """A holder that costs a fixed delay per window, the way an agent's drop-box read does."""

    def __init__(self, data: bytes = b"", delay: float = 0.0, short_at: int | None = None,
                 short_by: int = 0):
        self.data = data
        self.delay = delay
        self.short_at = short_at
        self.short_by = short_by
        #: how many reads were in flight at once, and the peak of that
        self.live = 0
        self.peak = 0
        #: every window it was asked for, in order
        self.calls: list[tuple[int, int]] = []

    async def read_file_window(self, path, *, length, offset=None, behind=None):
        self.live += 1
        self.peak = max(self.peak, self.live)
        self.calls.append((int(offset or 0), int(length)))
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            size = len(self.data)
            start = min(int(offset or 0), size)
            end = min(size, start + length)
            if self.short_at is not None and start == self.short_at:
                end = min(end, start + self.short_by)
            return self.data[start:end], size, 0.0
        finally:
            self.live -= 1


async def _read_chunks(holder, path: str, chunk: int, *, first: bytes | None = None,
                       complete: bool = False) -> tuple[bytes, float]:
    """Drain ``_NodeChunks`` off the loop, as the trim's worker thread does, and time it."""
    loop = asyncio.get_running_loop()
    started = time.monotonic()

    def drain() -> bytes:
        return b"".join(transfer._NodeChunks(holder, path, loop, chunk, first=first,
                                             complete=complete))

    body = await asyncio.wait_for(loop.run_in_executor(None, drain), 30.0)
    return body, time.monotonic() - started


@pytest.mark.asyncio
async def test_a_clip_whose_scan_outlasts_the_grace_sends_its_status_line_first(monkeypatch,
                                                                               tmp_path):
    """A slow source: ``prepare`` returns while the prefix is still scanning, and the body ends."""
    _bounds(monkeypatch, stall=5.0, slot=5.0, queue=3)
    root, acmi = _export(tmp_path)
    holder = SlowSource(acmi.read_bytes(), delay=0.02)
    flight = _with_flight(root)["aircraft"][0]

    started = time.monotonic()
    prepared = await transfer.prepare(holder, str(acmi), flight=flight, chunk=16, grace=0.05)
    opened = time.monotonic() - started
    assert opened < 0.5, f"the status line waited {opened:.2f}s for the prefix pass"

    body = b"".join([piece async for piece in prepared.pieces])
    assert body.startswith(b"\xef\xbb\xbfFileType=text/acmi/tacview")
    assert body == await _trimmed(FakeNode(), acmi, flight), "the early answer cut a different clip"
    assert _free_slots() == transfer.CLIP_LIMIT, "the clip's slot was never handed back"
    assert not _live_runs()


async def _trimmed(holder, acmi, flight) -> bytes:
    """The same clip prepared the unbounded way, so a body can be compared against it."""
    prepared = await transfer.prepare(holder, str(acmi), flight=flight, grace=None)
    return b"".join([piece async for piece in prepared.pieces])


@pytest.mark.asyncio
async def test_a_window_past_the_last_frame_is_refused_from_the_tail_without_scanning(monkeypatch,
                                                                                     tmp_path):
    """Two bounded reads of the END answer it: the prefix pass never starts, the answer is a 404."""
    _bounds(monkeypatch, stall=5.0, slot=5.0, queue=3)
    root, acmi = _export(tmp_path)
    holder = SlowSource(acmi.read_bytes(), delay=0.01)
    stale = dict(_with_flight(root)["aircraft"][0])
    stale.update({"created_offset": 5000.0, "deleted_offset": 5100.0})

    with pytest.raises(transfer.FlightUnavailable):
        await transfer.prepare(holder, str(acmi), flight=stale, grace=1.0)

    assert len(holder.calls) == 1, f"the refusal still walked the file: {holder.calls}"
    assert holder.calls[0] == (0, transfer.DOWNLOAD_CHUNK)
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_a_window_past_the_last_frame_of_a_zip_is_still_refused(monkeypatch, tmp_path):
    """A wrapped recording keeps its frames compressed: the scan's own refusal still answers it."""
    _bounds(monkeypatch, stall=5.0, slot=5.0, queue=3)
    root, acmi = _export(tmp_path)
    zipped = root / "2024-06" / "rec-2.zip.acmi"
    with zipfile.ZipFile(zipped, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("recording.acmi", acmi.read_bytes())
    stale = dict(_with_flight(root)["aircraft"][0])
    stale.update({"created_offset": 5000.0, "deleted_offset": 5100.0})

    with pytest.raises(transfer.FlightUnavailable):
        await transfer.prepare(FakeNode(), str(zipped), flight=stale, grace=1.0)
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_the_probe_window_is_the_first_window_the_scan_reads():
    """A clip must not pay for the probe twice: the window it read is handed to the scan."""
    data = bytes(range(256)) * 200          # 51 200 bytes, 13 windows of 4 KiB
    holder = SlowSource(data)
    body, _elapsed = await _read_chunks(holder, "rec.acmi", 4096, first=data[:4096])

    assert body == data, "the probe window was not handed over as the first chunk"
    assert holder.calls[0][0] == 4096, f"the scan re-read the probe window: {holder.calls[:2]}"
    assert len(holder.calls) == -(-len(data) // 4096) - 1, \
        f"the scan read {len(holder.calls)} windows behind the probe it was handed"


@pytest.mark.asyncio
async def test_a_scan_that_stops_at_its_end_reads_nothing_more():
    """A probe that already held the whole file leaves the scan nothing to ask the node for."""
    data = b"#0\n1,Type=F-16C_50\n"
    holder = SlowSource(data)
    body, _elapsed = await _read_chunks(holder, "rec.acmi", 4096, first=data, complete=True)

    assert body == data
    assert holder.calls == [], f"a complete probe still asked the node for {holder.calls}"


# ------------------------------------- pin 8: the catalogue span, before a single read

def _wrapped(root: Path, source: Path, name: str = "rec-2.zip.acmi") -> Path:
    """The recording's file as DCS writes it with compression on: a zip around the ACMI."""
    zipped = root / "2024-06" / name
    with zipfile.ZipFile(zipped, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("recording.acmi", Path(source).read_bytes())
    return zipped


def _wrapped_row(root: Path, *, span: float | None) -> dict:
    """A row naming the wrapped file, its frame span as the index wrote it — or none at all."""
    row = _with_flight(root)
    row["path"] = "2024-06/rec-2.zip.acmi"
    row["duration"] = span
    return row


async def _clip(app, flight: int = FLIGHT_OBJECT_ID):
    """One replay download of the fixture recording's own flight."""
    async with asgi_client(app) as http:
        return await http.get(f"{site_pages.REPLAYS_PATH}/2/download?"
                              f"{site_replays.FLIGHT_PARAM}={flight}")


@pytest.mark.asyncio
async def test_a_wrapped_clip_past_the_rows_span_answers_404_without_a_single_read(
        bus, config_dir, tmp_path):
    """The span ends before the window starts: the not-found page, and the node is never asked."""
    root, acmi = _export(tmp_path)
    _wrapped(root, acmi)
    # the row's span ends at 15 s; the fixture flight joins at 30 s, so its window starts at 20 s
    bus.apool.recordings = [_wrapped_row(root, span=15.0)]
    fake = FakeNode()
    bus.node.all_nodes = {"NODE-1": fake}
    app, _ = build(config_dir)

    answer = await _clip(app)

    assert answer.status_code == 404, f"an out-of-span clip answered {answer.status_code}"
    assert site_replays.NOT_FOUND in answer.text
    assert fake.calls == [], f"the refusal read the recording: {fake.calls}"
    assert _free_slots() == transfer.CLIP_LIMIT, "the refusal left a clip slot held"


@pytest.mark.asyncio
async def test_a_wrapped_clip_inside_the_rows_span_is_the_clip_the_unindexed_row_gives(
        bus, config_dir, tmp_path):
    """The control: a span that admits the window never changes the bytes handed over."""
    root, acmi = _export(tmp_path)
    _wrapped(root, acmi)
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    app, _ = build(config_dir)

    bus.apool.recordings = [_wrapped_row(root, span=3725.0)]
    indexed = await _clip(app)
    bus.apool.recordings = [_wrapped_row(root, span=None)]
    unindexed = await _clip(app)

    assert indexed.status_code == 200, f"a clip inside the span answered {indexed.status_code}"
    assert unindexed.status_code == 200, f"an unindexed clip answered {unindexed.status_code}"
    assert indexed.content.startswith(b"\xef\xbb\xbfFileType=text/acmi/tacview")
    assert indexed.content == unindexed.content, \
        "the catalogue span changed the bytes of a clip it admits"


@pytest.mark.asyncio
async def test_a_wrapped_clip_with_no_measured_span_still_downloads(bus, config_dir, tmp_path):
    """A NULL or 0 span is a catalogue figure the index never measured: never a refusal."""
    root, acmi = _export(tmp_path)
    _wrapped(root, acmi)
    fake = FakeNode()
    bus.node.all_nodes = {"NODE-1": fake}
    app, _ = build(config_dir)

    for span in (None, 0.0):
        bus.apool.recordings = [_wrapped_row(root, span=span)]
        answer = await _clip(app)
        assert answer.status_code == 200, f"a clip with span={span} answered {answer.status_code}"
        assert answer.content.startswith(b"\xef\xbb\xbfFileType=text/acmi/tacview")
    assert fake.calls, "the clip was handed over without reading the recording"


def _long_plain(path: Path, frames: int = 90_000) -> Path:
    """A plain recording longer than one download window, so its tail is a SECOND read."""
    lines = ["FileType=text/acmi/tacview", "FileVersion=2.2",
             "0,ReferenceTime=2026-12-01T19:00:00Z"]
    for offset in range(1, frames + 1):
        lines.append(f"#{offset}")
        lines.append(f"1,T={offset}")
    path.write_bytes("\r\n".join(lines).encode("utf-8"))
    return path


@pytest.mark.asyncio
async def test_a_plain_route_clip_with_no_span_is_still_refused_from_the_tail(
        bus, config_dir, tmp_path):
    """The tail probe is untouched: two bounded reads decide it, the prefix pass never starts."""
    root = tmp_path / "export"
    (root / "2024-06").mkdir(parents=True)
    plain = _long_plain(root / "2024-06" / "rec-2.acmi")
    total = plain.stat().st_size
    assert total > transfer.DOWNLOAD_CHUNK, "the fixture fits in one window; its tail is never read"

    row = _with_flight(root)
    row["duration"] = None
    row["aircraft"][0].update({"created_offset": 99_999.0, "deleted_offset": 100_099.0})
    bus.apool.recordings = [row]
    fake = FakeNode()
    bus.node.all_nodes = {"NODE-1": fake}
    app, _ = build(config_dir)

    answer = await _clip(app)

    assert answer.status_code == 404, f"a past-the-end clip answered {answer.status_code}"
    assert site_replays.NOT_FOUND in answer.text
    assert [offset for _path, offset in fake.calls] == [0, total - transfer.TAIL_PROBE], \
        f"the answer was not the head-and-tail probe: {fake.calls}"
    assert _free_slots() == transfer.CLIP_LIMIT



# ------------------------------------- pin 9: the clip resumes at its checkpoint
#
# THE CHECKPOINT IS AN ACCELERATOR AND NOTHING ELSE. Every case below asserts the SAME download a
# from-zero clip produces, byte for byte — not merely that no exception surfaced — because the one
# thing a checkpoint may change is how long the clip takes. A checkpoint that is not this file's (a
# size or a digest the index did not store), one whose bytes will not decode, and one whose frame
# marker the file does not carry all reach the identical body: the first three before a byte of the
# trim, the last one by restarting the trim from zero before it has written anything.


def _recording(path: Path, *, seconds: int = 120, title: str = "Seeded") -> Path:
    """A plain recording whose objects 1, 2 and 7 are alive from its own first frame.

    Every second is one frame and every object rewrites its own telemetry, so the accumulated state
    a trim rebuilds is a real one: the seeded path and the from-zero path have something to disagree
    about if either mis-replays a frame.
    """
    lines = ["FileType=text/acmi/tacview", "FileVersion=2.2",
             f"0,ReferenceTime=2026-12-01T19:00:00Z,Title={title}",
             "1,Type=Air+FixedWing,Name=F-16C_50,Pilot=Alpha,Color=Blue",
             "2,Type=Air+FixedWing,Name=F-16C_50,Pilot=Bravo,Color=Red",
             "7,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Pilot07,Color=Green"]
    for offset in range(1, seconds + 1):
        lines.append(f"#{offset}")
        for object_id in (1, 2, 7):
            lines.append(f"{object_id},T={offset + object_id * 0.5:g},HDG={object_id * 10}")
    path.write_bytes("\r\n".join(lines).encode("utf-8"))
    return path


def _checkpoints(path: Path, *, every: float = 30.0) -> list[tuple[float, transfer.StoredCheckpoint]]:
    """Every checkpoint the index pass would store for *path*, as ``(offset, stored)`` pairs."""
    data = path.read_bytes()
    stored: list[tuple[float, transfer.StoredCheckpoint]] = []
    with acmi.open_acmi(path) as stream:
        lines = acmi._Lines(stream)
        header = acmi.read_header(lines)

        def capture(offset: float, marker: str, state: dict) -> None:
            stored.append((offset, transfer.StoredCheckpoint(
                payload=pack(state, offset, marker, header.file_type, header.file_version,
                             header.reference_time),
                source_size=len(data),
                source_fingerprint=hashlib.sha1(data[:transfer.SEED_HEAD_BYTES]).hexdigest())))

        acmi._scan(lines, header, on_checkpoint=capture, every=every)
    return stored


def _at(stored: list[tuple[float, transfer.StoredCheckpoint]],
        start: float) -> transfer.StoredCheckpoint:
    """The checkpoint a reader picks for a window starting at *start*: nearest at or before it."""
    picked = [seed for offset, seed in stored if offset <= start]
    assert picked, f"the fixture has no checkpoint at or before {start:g}"
    return picked[-1]


def _flight(created: float, deleted: float, object_id: int = 7) -> dict:
    """One aircraft row, the shape ``prepare`` reads its window from."""
    return {"object_id": object_id, "pilot": "Pilot07", "created_offset": created,
            "deleted_offset": deleted}


async def _clip_body(holder, path: Path, flight: dict, seed=None,
                     chunk: int = transfer.DOWNLOAD_CHUNK) -> bytes:
    """One clip's whole body, the unbounded way, so two runs can be compared by their bytes."""
    prepared = await transfer.prepare(holder, str(path), flight=flight, seed=seed, grace=None,
                                      chunk=chunk)
    return b"".join([piece async for piece in prepared.pieces])


@pytest.mark.asyncio
async def test_a_seeded_clip_is_the_from_zero_clip_byte_for_byte(tmp_path, monkeypatch):
    """Windows at a checkpoint's own frame, mid-interval and a few seconds past one."""
    path = _recording(tmp_path / "seeded.acmi", seconds=150)
    stored = _checkpoints(path)
    assert [offset for offset, _seed in stored] == [30.0, 60.0, 90.0, 120.0, 150.0]

    resumes: list[bool] = []
    real = transfer.trim_stream

    def spy(chunks, write, start, end=None, seed=None):
        resumes.append(seed is not None)
        return real(chunks, write, start, end, seed)

    for created, deleted in ((40.0, 70.0), (75.0, 100.0), (125.0, 145.0)):
        flight = _flight(created, deleted)
        start = created - transfer.FLIGHT_MARGIN
        from_zero = await _clip_body(FakeNode(), path, flight)
        seeded_holder = FakeNode()
        resumes.clear()
        monkeypatch.setattr(transfer, "trim_stream", spy)
        seeded = await _clip_body(seeded_holder, path, flight, seed=_at(stored, start))
        monkeypatch.undo()

        assert seeded == from_zero, f"the seeded clip at {start:g} is not the from-zero clip"
        assert seeded_holder.calls, "the seeded clip read the recording not at all"
        assert resumes == [True], \
            f"the clip at {start:g} did not resume: it {resumes and 'restarted' or 'ran nothing'}"
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_a_clip_with_no_checkpoint_is_the_from_zero_clip(tmp_path):
    """Case 1: the read answers no row, and the clip is today's clip."""
    path = _recording(tmp_path / "no-row.acmi", seconds=90)
    flight = _flight(60.0, 80.0)

    from_zero = await _clip_body(FakeNode(), path, flight)
    unseeded = await _clip_body(FakeNode(), path, flight, seed=transfer.checkpoint_seed(None))

    assert transfer.checkpoint_seed(None) is None
    assert unseeded == from_zero
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong", ["size", "fingerprint"])
async def test_a_checkpoint_of_another_file_is_dropped_before_the_trim(tmp_path, wrong):
    """Cases 2 and 3: a size or a digest the index did not store is not this file's checkpoint."""
    path = _recording(tmp_path / f"stale-{wrong}.acmi", seconds=90)
    flight = _flight(60.0, 80.0)
    seed = _at(_checkpoints(path), flight["created_offset"] - transfer.FLIGHT_MARGIN)
    stale = replace(seed, **({"source_size": seed.source_size + 1} if wrong == "size"
                             else {"source_fingerprint": "0" * 40}))

    from_zero = await _clip_body(FakeNode(), path, flight)
    holder = FakeNode()
    body = await _clip_body(holder, path, flight, seed=stale)

    assert body == from_zero
    assert holder.calls, "the clip read the recording not at all"
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_a_recording_grown_after_the_index_is_the_from_zero_clip(tmp_path):
    """Case 4: the file moved under its row, so the checkpoint's size no longer matches."""
    path = _recording(tmp_path / "grown.acmi", seconds=90)
    flight = _flight(60.0, 80.0)
    seed = _at(_checkpoints(path), flight["created_offset"] - transfer.FLIGHT_MARGIN)
    with path.open("ab") as handle:                    # the recorder appended after the pass
        handle.write(b"\r\n#91\r\n7,T=91\r\n")

    from_zero = await _clip_body(FakeNode(), path, flight)
    body = await _clip_body(FakeNode(), path, flight, seed=seed)

    assert body == from_zero
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_a_corrupted_payload_is_the_from_zero_clip(tmp_path):
    """Case 6: bytes that will not decode are nothing to resume from."""
    path = _recording(tmp_path / "corrupt.acmi", seconds=90)
    flight = _flight(60.0, 80.0)
    seed = _at(_checkpoints(path), flight["created_offset"] - transfer.FLIGHT_MARGIN)

    from_zero = await _clip_body(FakeNode(), path, flight)
    body = await _clip_body(FakeNode(), path, flight, seed=replace(seed, payload=b"\x00 not zlib"))

    assert body == from_zero
    assert _free_slots() == transfer.CLIP_LIMIT


def _foreign(seed: transfer.StoredCheckpoint, marker: str) -> transfer.StoredCheckpoint:
    """*seed* with another recording's frame marker — the same state, a frame this file lacks."""
    base = unpack(seed.payload)
    return replace(seed, payload=pack(base.state, base.offset, marker, base.file_type,
                                      base.file_version, base.reference_time))


@pytest.mark.asyncio
async def test_a_marker_the_file_does_not_carry_restarts_from_zero_before_a_byte(tmp_path,
                                                                               monkeypatch):
    """Cases 5 and 7: the checkpoint is this file's, but its frame is nowhere in the stream."""
    path = _recording(tmp_path / "marker.acmi", seconds=90)
    flight = _flight(60.0, 80.0)
    seed = _foreign(_at(_checkpoints(path), 50.0), "#905.5")

    from_zero = await _clip_body(FakeNode(), path, flight)

    attempts: list[tuple[bool, int]] = []
    real = transfer.trim_stream

    def spy(chunks, write, start, end=None, seed=None):
        offered: list[str] = []

        def counted(text: str):
            offered.append(text)
            return write(text)

        try:
            return real(chunks, counted, start, end, seed)
        finally:
            attempts.append((seed is None, len(offered)))

    monkeypatch.setattr(transfer, "trim_stream", spy)

    body = await _clip_body(FakeNode(), path, flight, seed=seed)

    assert body == from_zero, "a clip that could not follow its checkpoint is not the from-zero clip"
    assert attempts[0] == (False, 0), \
        f"the seeded attempt wrote {attempts[0][1]} pieces of a body before it failed"
    assert [from_zero_pass for from_zero_pass, _count in attempts] == [False, True], \
        f"the clip did not restart exactly once from zero: {attempts}"
    assert attempts[1][1] > 0, "the restart produced no document"
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_a_seed_taken_from_another_recording_is_the_from_zero_clip(tmp_path):
    """Pin 4: another recording's checkpoint cannot change one byte of this download."""
    path = _recording(tmp_path / "target.acmi", seconds=90, title="Target")
    other = _recording(tmp_path / "other.acmi", seconds=95, title="Other")
    flight = _flight(60.0, 80.0)

    # the OTHER recording's payload, wearing the TARGET file's identity: every check passes, and the
    # marker is the one thing left to catch it
    foreign = _foreign(_at(_checkpoints(other), 50.0), "#905.5")
    foreign = replace(foreign, source_size=path.stat().st_size,
                      source_fingerprint=hashlib.sha1(
                          path.read_bytes()[:transfer.SEED_HEAD_BYTES]).hexdigest())

    from_zero = await _clip_body(FakeNode(), path, flight)
    body = await _clip_body(FakeNode(), path, flight, seed=foreign)

    assert body == from_zero
    assert body.startswith(b"\xef\xbb\xbfFileType=text/acmi/tacview"), \
        "the restart wrote something other than the clip"
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_a_window_past_the_last_frame_is_refused_with_and_without_a_seed(tmp_path):
    """Pin 11: a checkpoint never turns the not-found answer into a 200 with an empty body."""
    path = _recording(tmp_path / "past-end.acmi", seconds=90)
    stale = _flight(5000.0, 5100.0)
    seed = _at(_checkpoints(path), 60.0)

    with pytest.raises(transfer.FlightUnavailable):
        await transfer.prepare(FakeNode(), str(path), flight=stale, grace=1.0)
    with pytest.raises(transfer.FlightUnavailable):
        await transfer.prepare(FakeNode(), str(path), flight=stale, seed=seed, grace=1.0)
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_the_download_route_resumes_from_the_checkpoint_it_read(bus, config_dir, tmp_path,
                                                                     monkeypatch):
    """The page reads ONE checkpoint for the window it is about to clip, and hands it to the trim."""
    from services.webservice import site_reads

    root = tmp_path / "export"
    (root / "2024-06").mkdir(parents=True)
    acmi_path = _recording(root / "2024-06" / "rec-2.acmi", seconds=90)
    row = _with_flight(root)
    row["aircraft"][0].update({"created_offset": 60.0, "deleted_offset": 80.0})
    row["duration"] = 90.0
    bus.apool.recordings = [row]
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    app, _ = build(config_dir)

    seen: list[tuple[Any, float]] = []
    stored = _checkpoints(acmi_path)

    async def answering(_site, _pool, recording_id, start):
        seen.append((recording_id, start))
        return {"payload": _at(stored, start).payload,
                "source_size": _at(stored, start).source_size,
                "source_fingerprint": _at(stored, start).source_fingerprint}

    async def silent(_site, _pool, recording_id, start):
        return None

    monkeypatch.setattr(site_reads, "replay_checkpoint", silent)
    unseeded = await _clip(app)

    monkeypatch.setattr(site_reads, "replay_checkpoint", answering)
    seeded = await _clip(app)

    assert seen == [(2, 60.0 - transfer.FLIGHT_MARGIN)], \
        f"the route asked for the wrong checkpoint: {seen}"
    assert seeded.status_code == 200, f"a seeded clip answered {seeded.status_code}"
    assert seeded.content == unseeded.content, \
        "the route's checkpoint changed the bytes of the clip it accelerated"
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_the_download_route_answers_the_same_not_found_document_with_and_without_a_checkpoint(
        bus, config_dir, tmp_path, monkeypatch):
    """Pin 11: a checkpoint never turns a past-the-last-frame window into a 200 with an empty body."""
    from services.webservice import site_reads

    root, acmi_path = _export(tmp_path)
    stale = _with_flight(root)
    stale["aircraft"][0].update({"created_offset": 5000.0, "deleted_offset": 5100.0})
    stale["duration"] = None                  # the span cannot decide: the scan's own refusal does
    bus.apool.recordings = [stale]
    bus.node.all_nodes = {"NODE-1": FakeNode()}
    app, _ = build(config_dir)

    async def checking(_site, _pool, recording_id, start):
        return {"payload": pack({1: {"Type": "Air+FixedWing"}}, 30.0, "#30", "text/acmi/tacview",
                                "2.2", datetime(2026, 12, 1, 19, 0, tzinfo=None)),
                "source_size": acmi_path.stat().st_size,
                "source_fingerprint": hashlib.sha1(
                    acmi_path.read_bytes()[:transfer.SEED_HEAD_BYTES]).hexdigest()}

    async def silent(_site, _pool, recording_id, start):
        return None

    monkeypatch.setattr(site_reads, "replay_checkpoint", silent)
    unseeded = await _clip(app)
    monkeypatch.setattr(site_reads, "replay_checkpoint", checking)
    seeded = await _clip(app)

    assert unseeded.status_code == 404, f"a past-the-end clip answered {unseeded.status_code}"
    assert seeded.status_code == 404, f"a seeded past-the-end clip answered {seeded.status_code}"
    assert seeded.text == unseeded.text, "the checkpoint changed the not-found answer"
    assert site_replays.NOT_FOUND in seeded.text
    assert _free_slots() == transfer.CLIP_LIMIT


@pytest.mark.asyncio
async def test_a_seeded_clip_of_a_recording_longer_than_one_window_still_resumes(tmp_path,
                                                                                monkeypatch):
    """The resumed stream runs to the recording's END, not to the window its marker sat in."""
    path = _recording(tmp_path / "windows.acmi", seconds=4000)
    flight = _flight(1000.0, 1400.0)
    seed = _at(_checkpoints(path), 990.0)
    # the marker sits far from the END: more than one read window of frames follows it
    assert path.stat().st_size > 200 * 1024, "the fixture is not longer than one read window"
    chunk = 64 * 1024

    from_zero = await _clip_body(FakeNode(), path, flight, chunk=chunk)
    resumes: list[bool] = []
    real = transfer.trim_stream

    def spy(chunks, write, start, end=None, seed=None):
        resumes.append(seed is not None)
        return real(chunks, write, start, end, seed)

    monkeypatch.setattr(transfer, "trim_stream", spy)
    seeded = await _clip_body(FakeNode(), path, flight, seed=seed, chunk=chunk)

    assert seeded == from_zero, "the seeded clip of a long recording is not the from-zero clip"
    assert resumes == [True], \
        f"the clip restarted instead of resuming past its marker's window: {resumes}"
    assert _free_slots() == transfer.CLIP_LIMIT
