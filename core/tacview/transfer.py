"""Streaming a Tacview recording off the node that holds it, whole or one flight clipped out.

ONE TRANSFER, TWO SURFACES: the public replay page (``services.webservice.pages.site_replays``) and
the machine route (``plugins.tacview.api``) both call :func:`prepare`; only the response rendering
differs, and neither surface owns a second copy of this code.

A HOLDER IS ANYTHING WITH ``read_file_window``: ``core.data.node.Node`` (a local ``seek`` on the
master, a one-shot window from an agent) and the tests' doubles alike. Nothing here reads a whole
file into memory: the body is yielded one :data:`DOWNLOAD_CHUNK` window at a time, and a clip is the
same windows typed into ``core.tacview.acmi.trim_stream``.

NO FASTAPI, NO TEMPLATE TYPE, NO SITE: this module is imported by a plugin in a process that serves
the bot's actions, so it must import without the web stack.
"""
from __future__ import annotations

import asyncio
import atexit
import hashlib
import logging
import os
import string
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, AsyncIterator, Mapping

from core.tacview.acmi import closed_archive, open_acmi_stream, trim_stream
from core.tacview.checkpoint import Seed, SeedUnusable, unpack

__all__ = [
    "DOWNLOAD_CHUNK",
    "DOWNLOAD_MEDIA_TYPE",
    "LIVE_MEDIA_TYPE",
    "ZIP_MAGIC",
    "GZIP_MAGIC",
    "ZIP_EOCD",
    "ZIP_EOCD_SIZE",
    "ZIP_CD",
    "ZIP_CD_ENTRY_SIZE",
    "FLIGHT_MARGIN",
    "SEED_HEAD_BYTES",
    "ACMI_WORKERS",
    "ACMI_POOL",
    "CLIP_LIMIT",
    "STATUS_GRACE",
    "TRANSFER_QUEUE_LIMIT",
    "SLOT_WAIT_TIMEOUT",
    "SLOT_WAIT_CEILING",
    "STREAM_STALL_TIMEOUT",
    "NODE_READ_TIMEOUT",
    "NODE_READ_GRACE",
    "clip_slots",
    "StoredCheckpoint",
    "checkpoint_seed",
    "FlightUnavailable",
    "TransferUnavailable",
    "TransferBusy",
    "Transfer",
    "file_path",
    "windows",
    "archive_slices",
    "flight_name",
    "is_open_archive",
    "live_name",
    "prepare",
]

log = logging.getLogger(__name__)

#: the seconds either side of a flight's own window that a clip keeps, so neither the first nor the
#: last frame of the sortie is cut off.
FLIGHT_MARGIN = 10.0

#: how many bytes of a recording's head are read when a checkpoint is offered. The one round trip the
#: head read already makes grows to this window, because the prefix is what says whether the
#: checkpoint still belongs to the file in front of us: its length and its digest are the two figures
#: the index stores beside every checkpoint.
SEED_HEAD_BYTES = 4096


@dataclass(frozen=True, slots=True)
class StoredCheckpoint:
    """A checkpoint as the reader receives it: the packed object state and the file it is valid for.

    ``source_size`` and ``source_fingerprint`` are the index's own record of the file the state was
    taken from — the stored size, and the digest of its first :data:`SEED_HEAD_BYTES`. A file that
    no longer answers both is a different file, whatever its name and its row say.
    """

    payload: bytes
    source_size: int
    source_fingerprint: str


def checkpoint_seed(row: Any) -> StoredCheckpoint | None:
    """One stored-checkpoint row as the reader's value, or ``None`` for a row it cannot read.

    *row* is what the site read answers: the packed state under ``payload`` and the file identity
    beside it. Anything short of that is no checkpoint, which costs the clip its acceleration and
    never its bytes.
    """
    if not isinstance(row, Mapping):
        return None
    try:
        payload = bytes(row["payload"])
        size = int(row["source_size"])
        fingerprint = str(row["source_fingerprint"] or "")
    except (KeyError, TypeError, ValueError):
        return None
    if not payload or not fingerprint:
        return None
    return StoredCheckpoint(payload=payload, source_size=size, source_fingerprint=fingerprint)


#: how much of the file one node read hands over. The primitive's own ceiling is 1 MiB, so this is
#: the largest window a single call may ask for and one chunk per call.
DOWNLOAD_CHUNK = 1024 * 1024

#: how long a clip transfer waits for its first piece before the route sends its status line
#: anyway. The scan that must finish first replays the recording from its first frame up to the
#: flight's start, applying every delta, at ~40 MB/s of unpacked text — minutes on a multi-GB
#: export — and nothing may leave the route until it does. A short wait still lets a refusal (a
#: window past the file's last frame) be answered as the not-found document when the answer is not
#: already known; past this bound the answer is a status line and the body starts when the preamble
#: is ready.
STATUS_GRACE = 1.0

#: how many bytes of the END of a plain recording are read to learn its last frame offset. That one
#: figure decides an out-of-range window before the scan starts, so a stale index row costs two
#: bounded reads instead of the whole prefix pass. 64 KiB covers the largest frame a real export
#: writes (one second of 60 objects with a few dozen properties each).
TAIL_PROBE = 64 * 1024

#: the media type of a recording: an ACMI is a text format, but it is handed over as a download and
#: the browser must never try to render it.
DOWNLOAD_MEDIA_TYPE = "application/octet-stream"

#: the media type of a live recording handed over as the text it reads: the bytes are ACMI text, and
#: the attachment header still keeps the browser from rendering them.
LIVE_MEDIA_TYPE = "text/plain"

#: the zip local file header's signature, which opens every member of an archive, the
#: end-of-central-directory record that closes an archive together with its fixed size, and the
#: central-directory entry that record points at with the length of its fixed prefix.
ZIP_MAGIC = b"PK\x03\x04"
#: the gzip header's magic: a wrapped export is compressed end to end, so its tail is not text.
GZIP_MAGIC = b"\x1f\x8b"
ZIP_EOCD = b"PK\x05\x06"
ZIP_EOCD_SIZE = 22
ZIP_CD = b"PK\x01\x02"
ZIP_CD_ENTRY_SIZE = 46

#: the threads that trim ACMI text. Trimming is CPU work with node reads interleaved, and it used to
#: run on the loop's default executor — the same threads aiohttp resolves DNS on — so a handful of
#: open clips starved every outbound connection of the process.
ACMI_WORKERS = 8

#: the pool that owns those threads: ``loop.run_in_executor(ACMI_POOL, ...)``, never
#: ``asyncio.to_thread``.
ACMI_POOL = ThreadPoolExecutor(max_workers=ACMI_WORKERS, thread_name_prefix="acmi")

#: how many clips may trim at once — one per pool thread, so a slot is never held by a transfer that
#: is only queued. A visitor without a slot waits for one instead of starting a trim; that wait is
#: bounded in number (:data:`TRANSFER_QUEUE_LIMIT`) and in time (:data:`SLOT_WAIT_TIMEOUT`,
#: :data:`SLOT_WAIT_CEILING`).
CLIP_LIMIT = ACMI_WORKERS

#: how many transfers may WAIT for a clip slot at once. The wait is cheap, but it is unbounded in
#: time, so it is bounded in NUMBER as well: past this many queued transfers a new one is refused
#: (:class:`TransferBusy`) instead of joining the wait. The whole-file path never waits for a slot
#: and is neither counted here nor capped.
TRANSFER_QUEUE_LIMIT = 16

#: how long a transfer keeps waiting for a clip slot while NOTHING on the surface hands a piece
#: over. A refusal therefore says the surface is stuck, never that it is busy: a slow-but-working
#: clip keeps its waiters alive, so a visitor is turned away only when no transfer at all is moving.
#: Above :data:`STREAM_STALL_TIMEOUT`, so a wedged holder frees its slot before its waiters give up.
SLOT_WAIT_TIMEOUT = 90.0

#: how long ONE transfer may wait for a clip slot in total, however much progress the holders make:
#: a clip surface that never empties must not park a request for the life of the process.
SLOT_WAIT_CEILING = 300.0

#: how long a worker waits for the response to TAKE one piece before it treats the response as
#: stalled. A socket left open without reading (a client that stopped, uvicorn's send flow control,
#: a half-open connection) costs this wait at most: the worker then stops, unwinds and hands its
#: clip slot back.
STREAM_STALL_TIMEOUT = 60.0

#: the slots of the loop that last drove this module: a semaphore belongs to the loop that first
#: awaits it, and a test harness runs each case on its own.
_slots: asyncio.Semaphore | None = None
_slots_loop: Any = None

#: how many transfers are WAITING for a slot right now, counted against
#: :data:`TRANSFER_QUEUE_LIMIT`. Written only on the loop, so a plain integer is enough.
_slot_waiters = 0

#: Every transfer holding a clip slot right now, mapped to when it took it. Read only to describe a
#: refusal, never to decide one. Written on the loop.
_holders: dict = {}

#: Pieces the module has handed to a response, over their whole life. A waiting transfer compares it
#: across one :data:`SLOT_WAIT_TIMEOUT` to tell a busy surface from a stuck one.
_progress = 0

#: how long ONE node window read may take. A window read on an agent is a round trip through the
#: ``files`` drop-box, so the bound is generous on purpose: it caps the WAIT for the node's answer,
#: never the trim's own CPU time, and a slow-but-answering node stays inside it.
NODE_READ_TIMEOUT = 30.0

#: the extra a worker thread allows over :data:`NODE_READ_TIMEOUT` on the future it blocks on, so a
#: loop that stopped turning is caught as well even though the read's own ``wait_for`` cannot fire.
NODE_READ_GRACE = 5.0


def clip_slots() -> asyncio.Semaphore:
    """The clip slots of the running loop, built once per loop."""
    global _slots, _slots_loop
    loop = asyncio.get_running_loop()
    if _slots is None or _slots_loop is not loop:
        _slots, _slots_loop = asyncio.Semaphore(CLIP_LIMIT), loop
    return _slots


def close_pool() -> None:
    """Stop accepting trims; one already running ends at its next hand-off."""
    ACMI_POOL.shutdown(wait=False, cancel_futures=True)


atexit.register(close_pool)


class FlightUnavailable(Exception):
    """A flight clip that holds no bytes: its window starts past the file's last frame."""


class TransferUnavailable(Exception):
    """A recording whose file the node cannot hand over at all — gone, unreadable, unreachable."""


class TransferBusy(TransferUnavailable):
    """A clip transfer the surface could not start now: no slot in time, or a full queue.

    Distinct from every other :class:`TransferUnavailable` because the file IS there and the request
    is welcome later: the answer is a retry instruction (a ``503`` with ``Retry-After``), never the
    not-found document a missing file earns.
    """


def _busy_reason(waited: float) -> str:
    """The refusal sentence: how long the wait was, and what held the slots through it.

    Naming the holders is what turns a refusal from ``busy, retry`` into a diagnosis: a holder that
    has handed nothing over while a wait expired is a wedged transfer, and one that keeps producing
    is a recording too large to finish inside the ceiling.
    """
    now = time.monotonic()
    held = sorted(_holders.items(), key=lambda pair: pair[1])
    holding = "; ".join(
        f"{stream.label} for {now - since:.0f}s ({stream.produced / 1e6:.2f} MB handed over)"
        for stream, since in held[:4])
    if not holding:
        return f"no clip slot became free within {waited:.0f}s"
    return f"waited {waited:.0f}s for a clip slot and none released; held by {holding}"


async def _take_slot(stream: Any = None) -> None:
    """Take one clip slot, waiting only while the clip surface is still making progress.

    A free slot is taken at once and a transfer that never had to wait is never counted. A transfer
    that has to wait is counted against :data:`TRANSFER_QUEUE_LIMIT` for as long as it waits, and is
    refused with :class:`TransferBusy` immediately when the queue is full, when no piece has moved
    for :data:`SLOT_WAIT_TIMEOUT`, or when its total wait reaches :data:`SLOT_WAIT_CEILING`. A clip
    that is merely SLOW is never turned away: while the holders keep handing pieces over, its wait
    goes on.
    """
    global _slot_waiters
    slots = clip_slots()
    if not slots.locked():
        await slots.acquire()
        return
    if _slot_waiters >= TRANSFER_QUEUE_LIMIT:
        raise TransferBusy(
            f"{_slot_waiters} transfers are already waiting for a clip slot")
    _slot_waiters += 1
    started = time.monotonic()
    try:
        while True:
            seen = _progress
            try:
                async with asyncio.timeout(SLOT_WAIT_TIMEOUT):
                    await slots.acquire()
                return
            except TimeoutError:
                waited = time.monotonic() - started
                if _progress == seen or waited >= SLOT_WAIT_CEILING:
                    raise TransferBusy(_busy_reason(waited)) from None
    finally:
        _slot_waiters -= 1


# --------------------------------------------------------------------------------- the file path

def file_path(root: Any, path: Any) -> str | None:
    """The full path of a recording's file, or ``None`` when it leaves the recorded root.

    The stored ``path`` is relative to the exported directory the indexer scanned, '/'-separated.
    Anything absolute, anything carrying a drive letter and anything holding a ``..`` segment is
    refused here: a recording's row can only name a file below the root it was indexed from.
    """
    base = str(root or "").replace("\\", "/").rstrip("/")
    text = str(path or "").replace("\\", "/")
    if not base or not text or text.startswith("/"):
        return None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    if ":" in parts[0]:
        return None
    return base + "/" + "/".join(parts)


# --------------------------------------------------------------------------------- the names

def flight_name(path: Any, pilot: Any) -> str:
    """The download name of one flight: the recording's own name plus the pilot's.

    Anything that is not a plain file-name character is dropped, so an operator-supplied pilot name
    cannot add a path segment or a quote to the header.
    """
    base = os.path.splitext(os.path.basename(str(path or "")))[0] or "recording"
    allowed = set(string.ascii_letters + string.digits + "-_ ")
    who = "".join(char for char in str(pilot or "") if char in allowed).strip(" -_")
    return f"{base}-{who or 'flight'}.acmi"


def live_name(path: Any) -> str:
    """The download name of a live recording: its own name with the archive suffix dropped.

    ``…-DCS-Host-x.zip.acmi`` is handed over as the text it reads, so the name is the recording's,
    ending ``.acmi``. A stored name that is no ``.zip.acmi`` keeps its stem.
    """
    base = os.path.basename(str(path or "").replace("\\", "/")) or "recording.zip.acmi"
    if base.lower().endswith(".zip.acmi"):
        return base[: -len(".zip.acmi")] + ".acmi"
    return (os.path.splitext(base)[0] or "recording") + ".acmi"


# --------------------------------------------------------------------------------- the archive probe

def is_open_archive(head: Any, eocd: Any, entry: Any, total: Any) -> bool:
    """Whether a stored file is a zip archive that is NOT finished — hand over its text.

    True means "read the member and hand the recording over as text"; the verdict itself is
    :func:`core.tacview.acmi.closed_archive`'s, negated. A plain ``.txt.acmi``, a finished archive, an
    archive carrying several members and a file whose size is unknown are all False: those travel the
    byte path exactly as they are stored. An appended stream — an export DCS is still writing, which
    ends with the record of its last chunk — is NOT finished either, so it answers True.

    ``head`` is the file's first bytes, ``eocd`` its final :data:`ZIP_EOCD_SIZE` bytes, ``entry`` the
    :data:`ZIP_CD_ENTRY_SIZE` bytes of the central-directory entry the record points at (``None``
    when the record is missing or unreadable) and ``total`` the file's size. A file that does not
    open like a zip at all, and one shorter than the record, is False whatever its slices say: there
    is no member to read.
    """
    if not isinstance(total, int) or total < ZIP_EOCD_SIZE:
        return False
    if not bytes(head or b"").startswith(ZIP_MAGIC):
        return False
    return not closed_archive(bytes(head), bytes(eocd or b""),
                              None if entry is None else bytes(entry), total)


# --------------------------------------------------------------------------------- the windows

async def _node_read(holder: Any, path: str, *, length: int,
                     offset: int | None = None) -> tuple[Any, Any, Any]:
    """One node window read, bounded by :data:`NODE_READ_TIMEOUT`.

    A node that stops answering — a stopped agent, a ``files`` row the master never serves — is a
    FAILED READ, never an endless wait: the caller hears :class:`TransferUnavailable` naming the
    read, so the stream ends with its "stopped before its end" warning instead of holding a thread.
    A ``TimeoutError`` the READ ITSELF raised is the node's own report and travels on unchanged.
    """
    deadline = asyncio.timeout(NODE_READ_TIMEOUT)
    try:
        async with deadline:
            return await holder.read_file_window(path, length=length, offset=offset)
    except TimeoutError as exc:
        if not deadline.expired():      # the node's own timeout, not our bound
            raise
        raise TransferUnavailable(
            f"the node did not answer the file read at offset {offset} "
            f"within {NODE_READ_TIMEOUT:g}s") from exc


async def windows(holder: Any, path: str,
                  chunk: int = DOWNLOAD_CHUNK) -> AsyncIterator[bytes]:
    """Yield the file's bytes one bounded window at a time, in order.

    A file that disappears mid-stream ends the body there: the status line has already gone out, so
    the only honest answers left are a short body and a warning — never an exception that aborts the
    response with a traceback. *chunk* is the window size a call asks the node for; a caller that
    patches its own module constant passes it here.
    """
    offset = 0
    while True:
        try:
            piece, total, _identity = await _node_read(holder, path, length=chunk, offset=offset)
        except OSError as exc:
            log.warning("Replays: the recording stopped being readable mid-stream (%s).", exc)
            return
        except TransferUnavailable as exc:
            log.warning("Replays: the recording stopped being readable mid-stream (%s).", exc)
            return
        if not isinstance(piece, (bytes, bytearray)):
            return
        payload = bytes(piece)
        if not payload:
            return
        yield payload
        offset += len(payload)
        if isinstance(total, int) and offset >= total:
            return


async def archive_slices(holder: Any, path: str, head: bytes,
                         total: Any) -> tuple[bytes, bytes | None]:
    """The end-of-central-directory record of *path* and the directory entry it points at.

    The three reads the verdict needs come off the node in bounded windows, the same way the file
    itself does: four bytes from the head (already read by the caller), the final record, then the
    entry that record names. A file that does not open like a zip is not asked for anything else.
    """
    if not (isinstance(total, int) and total >= ZIP_EOCD_SIZE and head.startswith(ZIP_MAGIC)):
        return b"", None
    eocd, _total, _identity = await _node_read(holder, path, length=ZIP_EOCD_SIZE,
                                              offset=total - ZIP_EOCD_SIZE)
    eocd = bytes(eocd) if isinstance(eocd, (bytes, bytearray)) else b""
    if len(eocd) != ZIP_EOCD_SIZE or not eocd.startswith(ZIP_EOCD):
        return eocd, None
    offset = struct.unpack("<I", eocd[16:20])[0]
    entry, _total, _identity = await _node_read(holder, path, length=ZIP_CD_ENTRY_SIZE,
                                               offset=offset)
    return eocd, bytes(entry) if isinstance(entry, (bytes, bytearray)) else None


async def _read_window(holder: Any, path: str, offset: int,
                       chunk: int = DOWNLOAD_CHUNK) -> tuple[bytes, bool]:
    """One node window from *offset*, with whether it already reaches the end of the file."""
    piece, total, _identity = await _node_read(holder, path, length=chunk, offset=offset)
    payload = bytes(piece) if isinstance(piece, (bytes, bytearray)) else b""
    if not payload:
        return b"", True
    return payload, isinstance(total, int) and offset + len(payload) >= total


def _last_frame_in(payload: bytes | str) -> float | None:
    """The last ``#offset`` line of *payload*, or ``None`` when it holds no complete frame marker."""
    text = payload if isinstance(payload, str) else payload.decode("utf-8", "replace")
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("#"):
            continue
        try:
            return float(stripped[1:].strip())
        except ValueError:
            continue
    return None


async def last_frame_offset(holder: Any, path: str, head: bytes, total: Any) -> float | None:
    """The offset of the recording's last time frame, read from its TAIL, or ``None`` if unknown.

    A plain export ends with its last frame, so one bounded read of the end answers where the
    recording stops — which is all that is needed to refuse a window that starts past it, without
    replaying the whole file. A gzip- or zip-wrapped recording keeps its frames compressed, so its
    tail is not text and the answer is ``None``: that caller keeps the scan's own refusal.
    """
    if not isinstance(total, int) or total <= 0:
        return None
    opening = bytes(head or b"")
    if opening.startswith((ZIP_MAGIC, GZIP_MAGIC)):
        return None
    length = min(TAIL_PROBE, total)
    piece, _total, _identity = await _node_read(holder, path, length=length,
                                               offset=total - length)
    payload = bytes(piece) if isinstance(piece, (bytes, bytearray)) else b""
    return _last_frame_in(payload)


class _NodeChunks:
    """A sync iterator over a node's file windows, for the thread that trims them.

    ``read_file_window`` is a coroutine, so each window is scheduled on the request's own loop and
    awaited here; the trim that consumes these windows is plain CPU work and runs beside it. A
    ``stopped`` predicate ends the iteration, so a response that went away stops the reads instead
    of walking the rest of a file nobody is listening for.

    *first* is a window the caller has ALREADY read (the probe that decides the answer before a
    status line): it is handed over as the first chunk instead of being asked for again, so the
    probe costs no second read. *complete* says whether that window already reached the end.
    """

    __slots__ = ("_holder", "_path", "_loop", "_chunk", "_offset", "_done", "_stopped", "_first")

    def __init__(self, holder: Any, path: str, loop: Any, chunk: int = DOWNLOAD_CHUNK,
                 stopped: Any = None, first: bytes | None = None, complete: bool = False):
        self._holder = holder
        self._path = path
        self._loop = loop
        self._chunk = chunk
        self._first = bytes(first or b"")
        self._offset = len(self._first)
        self._done = bool(self._first) and complete
        self._stopped = stopped

    def __iter__(self) -> "_NodeChunks":
        return self

    def __next__(self) -> bytes:
        if self._first:
            payload, self._first = self._first, b""
            return payload
        if self._done or (self._stopped is not None and self._stopped()):
            self._done = True
            raise StopIteration
        pending = asyncio.run_coroutine_threadsafe(
            _read_window(self._holder, self._path, self._offset, self._chunk), self._loop)
        try:
            payload, complete = pending.result(timeout=NODE_READ_TIMEOUT + NODE_READ_GRACE)
        except TimeoutError:
            if pending.done():        # the read's OWN timeout: the node's report, not our wait
                raise
            pending.cancel()
            raise TransferUnavailable(
                f"the node did not answer the file read at offset {self._offset} "
                f"within {NODE_READ_TIMEOUT + NODE_READ_GRACE:g}s") from None
        if not payload:
            self._done = True
            raise StopIteration
        self._offset += len(payload)
        self._done = complete
        return payload


# --------------------------------------------------------------------------------- the producers

class _Streamed:
    """A worker thread's byte pieces, drained by the response that streams them.

    The worker hands one piece to the loop with ``call_soon_threadsafe`` and waits for the response
    to take it, so a slow reader slows the node reads instead of growing a buffer, and neither side
    polls: the loop is woken by the hand-off, the worker by the drain. A closed response sets the
    stop event and wakes the worker, which unwinds at its next hand-off.

    The worker runs on :data:`ACMI_POOL` behind one of :func:`clip_slots`, never on the loop's
    default executor. :meth:`open` takes the slot first — a refusal is answered while a status code
    is still ours — then waits for the first piece for at most a bounded grace, so a slow source
    delays the bytes and never the status line. :meth:`start` is for a producer whose first piece
    may legitimately arrive mid-body.

    NEITHER WAIT IS UNBOUNDED. A response that takes a piece and then stops reading costs at most
    :data:`STREAM_STALL_TIMEOUT` before the worker stops of its own accord, and a transfer that finds
    every slot taken is refused (:class:`TransferBusy`) instead of parking on the semaphore for the
    life of the process — but only once the surface STOPS producing (:data:`SLOT_WAIT_TIMEOUT`) or
    its total wait runs past :data:`SLOT_WAIT_CEILING`, so a slow clip keeps its visitors waiting
    instead of turning them away. A slot is released on every path out of :meth:`_run`, cancellation
    included, and :func:`_busy_reason` names whoever was holding it.

    THE END ALWAYS ARRIVES. The producer's terminal hand-off goes through
    :meth:`_finish`/:meth:`_post_end`, never through :meth:`offer`: a stopped stream, a full queue and a
    response that was closed all still deliver the sentinel, so a live consumer's body ends instead
    of waiting on a connection nobody will finish.
    """

    __slots__ = ("_loop", "_pieces", "_room", "_stop", "_done", "_first", "_failure", "_task",
                 "_holds_slot", "_take", "_label", "_sent")

    #: what the warning calls this stream when it stops before its end
    failure_note = "a stream"

    #: how many pieces may sit between the worker and the response; the hand-off keeps one in flight
    buffered = 2

    def __init__(self, loop: Any = None) -> None:
        self._loop = loop if loop is not None else asyncio.get_running_loop()
        self._pieces: asyncio.Queue = asyncio.Queue(maxsize=self.buffered)
        self._room = threading.Event()
        self._room.set()
        self._stop = threading.Event()
        self._done = object()
        self._first: bytes | None = None
        self._failure: BaseException | None = None
        self._task: asyncio.Task | None = None
        #: whether :meth:`_claim` took a clip slot this transfer still has to hand back
        self._holds_slot = False
        #: a take of the worker's first piece that was still pending when ``open``'s grace ran out
        self._take: asyncio.Future | None = None
        #: how a refusal names this transfer, and how much of its document has reached a response
        self._label = self.failure_note
        self._sent = 0

    @property
    def label(self) -> str:
        """What this transfer is called when a refusal lists the slot's holders."""
        return self._label

    @property
    def produced(self) -> int:
        """Bytes this transfer has handed to its response so far."""
        return self._sent

    def produce(self) -> None:
        """Feed the worker's pieces to :meth:`offer`, returning when the source ends."""
        raise NotImplementedError

    def stopped(self) -> bool:
        """Whether the response has gone away: the worker stops reading at its next check."""
        return self._stop.is_set()

    def _hand(self, piece: Any) -> bool:
        """Queue one piece on the loop; False when the loop is gone or the stream stopped."""
        loop = self._loop
        if self._stop.is_set() or loop.is_closed():
            self._stop.set()
            return False
        try:
            loop.call_soon_threadsafe(self._deliver, piece)
        except RuntimeError:      # the loop closed between the check and the call
            self._stop.set()
            return False
        return True

    def _deliver(self, piece: Any) -> None:
        """Queue a handed-over piece; a stopped stream drops it and wakes the worker to unwind.

        A queued piece is the module's progress signal as well: a transfer waiting for a slot reads
        it to tell a surface that is working through a big clip from one that is stuck.
        """
        global _progress
        if not self._stop.is_set():
            try:
                self._pieces.put_nowait(piece)
            except asyncio.QueueFull:     # a response that neither drains nor closed
                self._stop.set()
            else:
                _progress += 1
                if isinstance(piece, (bytes, bytearray)):
                    self._sent += len(piece)
                return
        self._room.set()

    def offer(self, piece: Any) -> bool:
        """Hand one piece to the loop and wait for it to be taken; False when the stream stops.

        The wait is bounded by :data:`STREAM_STALL_TIMEOUT`. A response that keeps its socket open
        without reading — a client that stopped, uvicorn's send flow control, a half-open connection
        — wakes nobody, so at the bound this worker marks the stream stopped and unwinds, which is
        what returns its clip slot to the surface. Only a real take, or the response's own close,
        finishes the wait sooner.
        """
        while not self._stop.is_set():
            self._room.clear()
            if not self._hand(piece):
                return False
            if not self._room.wait(STREAM_STALL_TIMEOUT):   # a response that neither drains nor closes
                self._stop.set()
                return False
            return not self._stop.is_set()
        return False

    def _post_end(self) -> None:
        """Queue the END sentinel on the loop, never dropping it: a body always learns it ended.

        Runs on the loop. A full queue means the response has not taken the pieces behind it yet;
        the sentinel still has to arrive, so the OLDEST queued piece is displaced for it — an
        unterminated body is the one outcome a transfer must never produce.
        """
        while True:
            try:
                self._pieces.put_nowait(self._done)
                break
            except asyncio.QueueFull:
                try:
                    self._pieces.get_nowait()
                except asyncio.QueueEmpty:
                    continue

    def _finish(self) -> None:
        """Hand the END of the producer to the loop from the worker thread, whatever ``_stop`` says."""
        loop = self._loop
        if loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._post_end)
        except RuntimeError:      # the loop closed between the check and the call
            return

    async def _claim(self) -> None:
        """Take one clip slot for this transfer; a refusal is raised while a status is still ours."""
        await _take_slot(self)
        self._holds_slot = True
        _holders[self] = time.monotonic()

    def _work(self) -> None:
        try:
            self.produce()
        except Exception as exc:  # a refused source: nothing more arrives
            self._failure = exc
        finally:
            # the END always reaches a live consumer, even when the stream stopped under it
            self._finish()

    async def _next(self) -> Any:
        """The worker's next hand-off, waking it once the piece is taken."""
        piece = await self._pieces.get()
        self._room.set()
        return piece

    async def _run(self) -> None:
        """Run the trim on the pool behind the slot :meth:`_claim` took, then hand the slot back."""
        try:
            try:
                await self._loop.run_in_executor(ACMI_POOL, self._work)
            except asyncio.CancelledError:
                self._stop.set()
                self._room.set()
                raise
        except Exception as exc:      # the pool refused the work: there is no piece to wait for
            if self._failure is None:
                self._failure = exc
            self._stop.set()
            self._room.set()
            self._post_end()
        finally:
            _holders.pop(self, None)
            if self._holds_slot:
                self._holds_slot = False
                clip_slots().release()

    def _begin(self) -> None:
        """Schedule the worker on the ACMI pool, behind the slot :meth:`_claim` took."""
        self._task = asyncio.create_task(self._run())

    async def open(self, grace: float | None = None) -> None:
        """Take a clip slot, start the worker and take its first piece — waiting *grace* s for it.

        The SLOT comes first and is awaited here, so a surface with every slot taken is refused
        (:class:`TransferBusy`) while the caller can still answer a retry instead of streaming a
        body that never carries a byte.

        With a *grace*, a producer whose first piece is still being computed (a clip replaying the
        recording up to its window) lets the caller send its status line instead of holding the
        response silent for the length of that scan. The take is NOT abandoned: it stays pending on
        :attr:`_take` and :meth:`pieces` yields its piece as the first of the body, so a slow scan
        delays the bytes, never the status line. A producer that ended inside the grace without a
        piece raises :class:`FlightUnavailable` — still while a status code is ours to choose.
        """
        await self._claim()
        self._begin()
        take = asyncio.ensure_future(self._next())
        self._take = take
        if grace is None:
            await asyncio.wait({take})
        else:
            await asyncio.wait({take}, timeout=grace)
        if not take.done():
            return                   # the status line goes out now; the body starts at the piece
        self._take = None
        piece = take.result()
        if piece is not self._done:
            self._first = piece
            return
        failure, self._failure = self._failure, None
        await self.close()
        raise FlightUnavailable(str(failure) if failure else "the stream ended before its first piece")

    async def pieces(self) -> AsyncIterator[bytes]:
        """Yield the pieces: the one :meth:`open` took, then the worker's, to the sentinel."""
        try:
            self._take, take = None, self._take
            if take is not None:
                piece = await take
                if piece is self._done:
                    # the status line has already gone out: an empty scan can only end the body
                    # here, and the reason is logged rather than answered
                    return
                yield piece
            if self._first is not None:
                yield self._first
                self._first = None
            while True:
                piece = await self._next()
                if piece is self._done:
                    return
                yield piece
        finally:
            if self._failure is not None:
                log.warning("Replays: %s stopped before its end (%s).", self.failure_note,
                            self._failure)
            await self.close()

    async def start(self) -> "_Streamed":
        """Take a clip slot and start the worker: the status line is already the answer.

        The one thing awaited is the SLOT, so a transfer refused as busy surfaces here — while the
        caller can still answer a retry — instead of streaming a body that never carries a byte.
        """
        await self._claim()
        self._begin()
        return self

    async def close(self) -> None:
        """Stop the worker at its next hand-off and wait for it to unwind."""
        self._stop.set()
        self._room.set()
        take, self._take = self._take, None
        if take is not None:
            take.cancel()
        task, self._task = self._task, None
        if task is None and self._holds_slot:      # claimed, but the worker was never scheduled
            self._holds_slot = False
            _holders.pop(self, None)
            clip_slots().release()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    def __del__(self) -> None:
        # a response whose body never started: the worker still stops at its next hand-off
        self._stop.set()
        self._room.set()


class _Clip(_Streamed):
    """One aircraft's trim in progress: the node's windows cut to the flight's own window.

    A *seed* — a checkpoint whose file identity matched — makes the trim resume at the checkpoint's
    frame instead of replaying the recording from its first. Everything that can make a seed
    unfollowable (a marker that does not open a line, a stream that ends before the window) is
    decided before the first piece is written, so a seed that fails is DROPPED and the whole clip is
    produced from zero instead: one extra pass, never a different body.
    """

    __slots__ = ("_holder", "_path", "_chunk", "_start", "_end", "_first_window", "_complete",
                 "_seed", "_offered")

    failure_note = "a flight clip"

    def __init__(self, holder: Any, path: str, start: float, end: float,
                 chunk: int = DOWNLOAD_CHUNK, first: bytes | None = None, complete: bool = False,
                 seed: Seed | None = None):
        super().__init__()
        self._holder = holder
        self._path = path
        self._chunk = chunk
        self._start = start
        self._end = end
        #: the window the caller's probe already read, handed to the scan instead of asked for again
        self._first_window = first
        self._complete = complete
        self._seed = seed
        #: whether a piece of the document has reached the response — the restart's one guard
        self._offered = False
        self._label = os.path.basename(self._path)

    def _windows(self) -> "_NodeChunks":
        """The node's windows as the trim reads them, from the caller's probe window on."""
        return _NodeChunks(self._holder, self._path, self._loop, self._chunk, self.stopped,
                           self._first_window, self._complete)

    def _emit(self, text: str) -> bool:
        """Hand one piece of the document to the response."""
        self._offered = True
        return self.offer(text.encode("utf-8"))

    def produce(self) -> None:
        if self._seed is not None and self._resume():
            return
        trim_stream(self._windows(), self._emit, self._start, self._end)

    def _resume(self) -> bool:
        """Produce the clip from the checkpoint; False when it must be produced from zero instead.

        A seed is followed only while nothing has been handed over: the trim stages its whole prefix
        before its first ``write``, so a refusal here is still a document with no bytes in it, and
        the restart below produces the identical one.
        """
        self._offered = False
        try:
            trim_stream(self._windows(), self._emit, self._start, self._end, seed=self._seed)
            return True
        except Exception as exc:      # the checkpoint cannot be followed, or the read failed
            if self._offered or self.stopped():
                raise
            log.warning("Replays: %s could not resume from its checkpoint (%s); reading it from "
                        "its first frame.", os.path.basename(self._path), exc)
            return False


class _LiveRecording(_Streamed):
    """A live archive in progress: the node's windows read as the recording they already hold.

    The archive's directory is written last, so the file is not an archive yet while its member is
    on disk. The reader walks the member's local header, and what leaves here is the ACMI text —
    never the unfinished zip.
    """

    __slots__ = ("_holder", "_path", "_chunk")

    failure_note = "a live recording"

    def __init__(self, holder: Any, path: str, chunk: int = DOWNLOAD_CHUNK):
        super().__init__()
        self._holder = holder
        self._path = path
        self._chunk = chunk
        self._label = os.path.basename(path)

    def produce(self) -> None:
        for text in open_acmi_stream(_NodeChunks(self._holder, self._path, self._loop,
                                                 self._chunk, self.stopped)):
            piece = text.encode("utf-8") if isinstance(text, str) else bytes(text)
            if piece and not self.offer(piece):
                return


# --------------------------------------------------------------------------------- the transfer

@dataclass(frozen=True)
class Transfer:
    """One prepared answer: the bytes to send, their media type, and the download's file name."""

    media_type: str
    filename: str
    pieces: AsyncIterator[bytes]


def _resume_from(head: bytes, total: Any, seed: StoredCheckpoint) -> Seed | None:
    """The seed a trim may resume from, or ``None`` when the checkpoint is not this file's.

    Three refusals, each answering ``None`` so the clip simply takes its from-zero path: a size the
    index did not store, a prefix digest that differs from the one it stored (the same recording
    re-exported at the same length is a different file), and payload bytes that will not decode.
    """
    if not isinstance(total, int) or total != seed.source_size:
        log.debug("Replays: checkpoint size %s is not the file's %s; not used.",
                  seed.source_size, total)
        return None
    if hashlib.sha1(head).hexdigest() != seed.source_fingerprint:
        log.debug("Replays: checkpoint fingerprint does not match the file; not used.")
        return None
    try:
        return unpack(seed.payload)
    except SeedUnusable as exc:
        log.debug("Replays: checkpoint payload unusable (%s); not used.", exc)
        return None


async def prepare(holder: Any, path: str, *, flight: Any = None,
                  chunk: int = DOWNLOAD_CHUNK, grace: float | None = STATUS_GRACE,
                  seed: StoredCheckpoint | None = None) -> Transfer:
    """Prepare the answer for *path*, whole or one aircraft's window, before any status line.

    *chunk* is the window size the node is asked for, so a caller's own (patched) constant governs
    the reads. *flight* is one ``tacview_aircraft`` row (``created_offset``/``deleted_offset``/``pilot``) or
    ``None`` for the whole file. A clip is OPENED here — its first piece awaited for at most *grace*
    seconds: a window that starts past the file's last frame raises :class:`FlightUnavailable` while
    the caller can still choose a 404, and a scan that outlasts the grace hands back a transfer
    whose body starts at its first piece, so the status line is never held back by the prefix pass.
    ``grace=None`` waits for that piece without a bound. A whole-file read that the node refuses
    raises :class:`TransferUnavailable`.

    The whole file travels as stored, except an archive whose directory is not written yet: that one
    is streamed through the ACMI reader, because Tacview and 7-zip both refuse such a file.

    *seed* is a stored checkpoint the caller read for this clip's window. It accelerates the trim and
    never changes it: the head read grows to :data:`SEED_HEAD_BYTES` (the same one round trip), and a
    checkpoint whose size or prefix digest is not this file's is dropped here, before a byte is
    produced. Everything else about the answer — its bytes, its refusals, its name — is today's.
    """
    if flight is not None:
        start = max(float(flight.get("created_offset") or 0.0) - FLIGHT_MARGIN, 0.0)
        end = float(flight.get("deleted_offset") or 0.0) + FLIGHT_MARGIN
        # ONE probe read decides what the scan would answer about a window past the recording's
        # last frame, and is handed to the scan as its first window: a stale index row costs one
        # bounded read (two when the recording is longer than the window) instead of the whole
        # prefix pass. A wrapped recording keeps its frames compressed, so its tail is not text and
        # the refusal stays the scan's own.
        try:
            first, total, _identity = await _node_read(
                holder, path, length=SEED_HEAD_BYTES if seed is not None else chunk, offset=0)
        except OSError as exc:          # gone, unreadable, unreachable: a report about the file
            raise TransferUnavailable(str(exc)) from exc
        first = bytes(first) if isinstance(first, (bytes, bytearray)) else b""
        resume = _resume_from(first, total, seed) if seed is not None else None
        complete = isinstance(total, int) and len(first) >= total
        last = None
        if first.startswith((ZIP_MAGIC, GZIP_MAGIC)):
            last = None                  # compressed tail: only the scan can tell
        elif complete:
            last = _last_frame_in(first)
        else:
            try:
                last = await last_frame_offset(holder, path, first[:len(ZIP_MAGIC)], total)
            except OSError as exc:
                raise TransferUnavailable(str(exc)) from exc
        if last is not None and start > last:
            raise FlightUnavailable(
                f"trim start {start:g} is past the last frame ({last:g}) of "
                f"{os.path.basename(path)}")
        clip = _Clip(holder, path, start, end, chunk, first, complete, resume)
        await clip.open(grace)
        return Transfer(media_type=DOWNLOAD_MEDIA_TYPE,
                        filename=flight_name(path, flight.get("pilot")),
                        pieces=clip.pieces())
    # The first window is the proof that the file is still there. A row can outlive its file — the
    # exporter rotates the directory or somebody deletes the recording after the index wrote the row
    # — and the node's read raises for it (FileNotFoundError, PermissionError, or a TimeoutError
    # while the node is unreachable). Any of those is a report about the file.
    try:
        head, total, _identity = await _node_read(holder, path, length=len(ZIP_MAGIC), offset=0)
    except OSError as exc:
        raise TransferUnavailable(str(exc)) from exc
    head = bytes(head or b"")
    opened = False
    try:
        eocd, entry = await archive_slices(holder, path, head, total)
        opened = is_open_archive(head, eocd, entry, total)
    except Exception as exc:      # a probe that cannot complete hands the file over as stored
        log.warning("Replays: %s could not be probed as an archive (%s); handed over as stored.",
                    os.path.basename(path), exc)
    if opened:
        live = await _LiveRecording(holder, path, chunk).start()
        return Transfer(media_type=LIVE_MEDIA_TYPE, filename=live_name(path),
                        pieces=live.pieces())
    name = os.path.basename(path) or "recording.acmi"
    return Transfer(media_type=DOWNLOAD_MEDIA_TYPE, filename=name,
                    pieces=windows(holder, path, chunk))
