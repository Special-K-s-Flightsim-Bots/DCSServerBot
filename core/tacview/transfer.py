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
import logging
import os
import string
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, AsyncIterator

from core.tacview.acmi import closed_archive, open_acmi_stream, trim_stream

__all__ = [
    "DOWNLOAD_CHUNK",
    "DOWNLOAD_MEDIA_TYPE",
    "LIVE_MEDIA_TYPE",
    "ZIP_MAGIC",
    "ZIP_EOCD",
    "ZIP_EOCD_SIZE",
    "ZIP_CD",
    "ZIP_CD_ENTRY_SIZE",
    "FLIGHT_MARGIN",
    "ACMI_WORKERS",
    "ACMI_POOL",
    "CLIP_LIMIT",
    "NODE_READ_TIMEOUT",
    "NODE_READ_GRACE",
    "clip_slots",
    "FlightUnavailable",
    "TransferUnavailable",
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

#: how much of the file one node read hands over. The primitive's own ceiling is 1 MiB, so this is
#: the largest window a single call may ask for and one chunk per call.
DOWNLOAD_CHUNK = 1024 * 1024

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
ZIP_EOCD = b"PK\x05\x06"
ZIP_EOCD_SIZE = 22
ZIP_CD = b"PK\x01\x02"
ZIP_CD_ENTRY_SIZE = 46

#: the threads that trim ACMI text. Trimming is CPU work with node reads interleaved, and it used to
#: run on the loop's default executor — the same threads aiohttp resolves DNS on — so a handful of
#: open clips starved every outbound connection of the process.
ACMI_WORKERS = 2

#: the pool that owns those threads: ``loop.run_in_executor(ACMI_POOL, ...)``, never
#: ``asyncio.to_thread``.
ACMI_POOL = ThreadPoolExecutor(max_workers=ACMI_WORKERS, thread_name_prefix="acmi")

#: how many clips may trim at once. A visitor without a slot waits for one instead of starting a
#: trim, so twenty simultaneous downloads pay for two trims, not twenty.
CLIP_LIMIT = 2

#: the slots of the loop that last drove this module: a semaphore belongs to the loop that first
#: awaits it, and a test harness runs each case on its own.
_slots: asyncio.Semaphore | None = None
_slots_loop: Any = None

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


class _NodeChunks:
    """A sync iterator over a node's file windows, for the thread that trims them.

    ``read_file_window`` is a coroutine, so each window is scheduled on the request's own loop and
    awaited here; the trim that consumes these windows is plain CPU work and runs beside it. A
    ``stopped`` predicate ends the iteration, so a response that went away stops the reads instead
    of walking the rest of a file nobody is listening for.
    """

    __slots__ = ("_holder", "_path", "_loop", "_chunk", "_offset", "_done", "_stopped")

    def __init__(self, holder: Any, path: str, loop: Any, chunk: int = DOWNLOAD_CHUNK,
                 stopped: Any = None):
        self._holder = holder
        self._path = path
        self._loop = loop
        self._chunk = chunk
        self._offset = 0
        self._done = False
        self._stopped = stopped

    def __iter__(self) -> "_NodeChunks":
        return self

    def __next__(self) -> bytes:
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
    default executor. :meth:`open` waits for the first piece, so a producer that ends without one
    (:class:`FlightUnavailable`) is known before a status line is sent; :meth:`start` is for a
    producer whose first piece may legitimately arrive mid-body.
    """

    __slots__ = ("_loop", "_pieces", "_room", "_stop", "_done", "_first", "_failure", "_task")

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
        """Queue a handed-over piece; a stopped stream drops it and wakes the worker to unwind."""
        if not self._stop.is_set():
            try:
                self._pieces.put_nowait(piece)
                return
            except asyncio.QueueFull:     # a response that neither drains nor closed
                self._stop.set()
        self._room.set()

    def offer(self, piece: Any) -> bool:
        """Hand one piece to the loop and wait for it to be taken; False when the stream stops.

        The wait is unbounded: a response that leaves its socket open without reading holds this
        worker (and one clip slot) until the response is cancelled, which is when ``close`` wakes it.
        """
        while not self._stop.is_set():
            self._room.clear()
            if not self._hand(piece):
                return False
            self._room.wait()     # the response's next take, or a close, wakes the worker
            return not self._stop.is_set()
        return False

    def _work(self) -> None:
        try:
            self.produce()
        except Exception as exc:  # a refused source: nothing more arrives
            self._failure = exc
        finally:
            self.offer(self._done)

    async def _next(self) -> Any:
        """The worker's next hand-off, waking it once the piece is taken."""
        piece = await self._pieces.get()
        self._room.set()
        return piece

    async def _run(self) -> None:
        """Hold one clip slot while the worker trims, then hand the slot back."""
        try:
            async with clip_slots():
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
            try:
                self._pieces.put_nowait(self._done)
            except asyncio.QueueFull:
                pass

    def _begin(self) -> None:
        """Schedule the worker on the ACMI pool, behind the clip slots."""
        self._task = asyncio.create_task(self._run())

    async def open(self) -> None:
        """Start the worker and wait for its first piece; a stream that ends first is refused."""
        self._begin()
        piece = await self._next()
        if piece is not self._done:
            self._first = piece
            return
        failure, self._failure = self._failure, None
        await self.close()
        raise FlightUnavailable(str(failure) if failure else "the stream ended before its first piece")

    async def pieces(self) -> AsyncIterator[bytes]:
        """Yield the pieces: the one :meth:`open` took, then the worker's, to the sentinel."""
        try:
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
        """Start the worker without waiting for a piece: the status line is already the answer."""
        self._begin()
        return self

    async def close(self) -> None:
        """Stop the worker at its next hand-off and wait for it to unwind."""
        self._stop.set()
        self._room.set()
        task, self._task = self._task, None
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    def __del__(self) -> None:
        # a response whose body never started: the worker still stops at its next hand-off
        self._stop.set()
        self._room.set()


class _Clip(_Streamed):
    """One aircraft's trim in progress: the node's windows cut to the flight's own window."""

    __slots__ = ("_holder", "_path", "_chunk", "_start", "_end")

    failure_note = "a flight clip"

    def __init__(self, holder: Any, path: str, start: float, end: float,
                 chunk: int = DOWNLOAD_CHUNK):
        super().__init__()
        self._holder = holder
        self._path = path
        self._chunk = chunk
        self._start = start
        self._end = end

    def produce(self) -> None:
        trim_stream(_NodeChunks(self._holder, self._path, self._loop, self._chunk, self.stopped),
                    lambda text: self.offer(text.encode("utf-8")), self._start, self._end)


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


async def prepare(holder: Any, path: str, *, flight: Any = None,
                  chunk: int = DOWNLOAD_CHUNK) -> Transfer:
    """Prepare the answer for *path*, whole or one aircraft's window, before any status line.

    *chunk* is the window size the node is asked for, so a caller's own (patched) constant governs
    the reads. *flight* is one ``tacview_aircraft`` row (``created_offset``/``deleted_offset``/``pilot``) or
    ``None`` for the whole file. A clip is OPENED here — its first piece awaited — so a window that
    starts past the file's last frame raises :class:`FlightUnavailable` while the caller can still
    choose a 404. A whole-file read that the node refuses raises :class:`TransferUnavailable`.

    The whole file travels as stored, except an archive whose directory is not written yet: that one
    is streamed through the ACMI reader, because Tacview and 7-zip both refuse such a file.
    """
    if flight is not None:
        start = max(float(flight.get("created_offset") or 0.0) - FLIGHT_MARGIN, 0.0)
        end = float(flight.get("deleted_offset") or 0.0) + FLIGHT_MARGIN
        clip = _Clip(holder, path, start, end, chunk)
        await clip.open()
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
