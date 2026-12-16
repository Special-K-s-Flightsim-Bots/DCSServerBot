"""The replay index: an export directory scanned into the recording tables, once per node.

One pass lists the export directory, parses only the files that are new, whose size or mtime
changed, or whose sortie is stored under another member's path, and reconciles the rows: nothing is
written for an unchanged file, rows whose file is gone are deleted, and the switch from a sortie's
live member to its closed archive keeps the recording's row id. ``core.tacview.acmi``'s scan pass
is the only parser used, so the aircraft rule is its rule; an instance whose
``index.checkpoint_minutes`` is above zero also stores that pass's object state at each interval
boundary, in the same flush as the recording's row.

The service decides which instances are indexed, from its own configuration, so a stopped instance
is scanned as well: it never needs a ``Server`` object. The tables belong to the Tacview plugin;
this service only reads and writes them, and scans nothing until that plugin's own migration has
committed (``Service.plugin_ready``).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time

from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping, Protocol, Sequence

from core import Service, ServiceRegistry, utils
from core.const import DEFAULT_TAG
from core.tacview.acmi import _Lines, _scan, open_acmi, read_header, zip_closed
from core.tacview.checkpoint import pack
from core.utils.helper import deep_merge
from discord.ext import tasks
from services.servicebus import ServiceBus
from services.webservice.sites import page_offered

__all__ = [
    "AircraftRow",
    "BackfillRow",
    "CheckpointRow",
    "FileInfo",
    "IndexStore",
    "RecordingRow",
    "Root",
    "SyncResult",
    "TacviewService",
    "backfill",
    "due",
    "export_path",
    "fingerprint_file",
    "instance_settings",
    "list_directory",
    "read_recording",
    "reconcile",
    "resolve_ucids",
    "roots",
    "sync",
]

#: Minutes between two scans when the instance's ``index`` block carries no ``minutes``.
DEFAULT_MINUTES = 5

#: Minutes between two checkpoints when the instance's ``index`` block carries no
#: ``checkpoint_minutes``. ``0`` records none.
DEFAULT_CHECKPOINT_MINUTES = 5

#: Bytes of a stored file the checkpoint fingerprint covers: the ACMI preamble, which carries the
#: recording's own ``ReferenceTime`` and ``Title``.
FINGERPRINT_BYTES = 4096

#: Minutes between two ticks. A tick only scans the roots whose interval elapsed.
TICK_MINUTES = 1.0

#: Seconds a file must be untouched before it is read. A zip archive keeps its directory at the END,
#: so an export still being written reads as "not a zip file" while its frames are already on disk.
WRITING_GRACE = 60.0

#: Seconds of reading one pass may do. A first pass over gigabytes of ACMI is cut into slices of
#: this length and continued on the next ticks; the rows already written are never read again.
PASS_BUDGET = 240.0

#: Seconds of checkpoint backfill one pass may do. A backfill re-reads recordings that are already
#: indexed but carry no checkpoint, once each; the parse is pure Python in a worker thread and holds
#: the interpreter for its whole length. Kept far below :data:`PASS_BUDGET` so a re-read of the whole
#: corpus never owns a pass that the report renderer shares — a pass that spends this stops reading
#: and continues on the next tick, and no row already stored is read again.
BACKFILL_BUDGET = 30.0

#: Seconds between two consecutive backfill reads. The parse itself stays in a worker thread; this
#: yield is for the event loop, so the tasks it holds are serviced while a backfill runs.
BACKFILL_PAUSE = 0.2

#: Hard ceiling for one pass. It exists to catch a hang — a database call that never returns, a share
#: that stops answering — because the scheduler loop is sequential and a stuck pass stalls every tick
#: after it. The normal bound is :data:`PASS_BUDGET`.
SCAN_TIMEOUT = 3600.0

#: Files between two progress lines of one pass.
PROGRESS_EVERY = 25

#: Rows written and committed together. A pass that is cancelled — a watchdog, a shutdown, a dropped
#: connection — must not lose the work it already did, so the rows go in as they are read.
FLUSH_EVERY = 10

log = logging.getLogger(__name__)


@dataclass(slots=True)
class FileInfo:
    """A recording file on disk, with the two values the index compares to detect a change."""

    path: str  # relative to the export directory, '/' separated
    size: int
    mtime: float


@dataclass(slots=True)
class AircraftRow:
    object_id: int
    type: str
    name: str
    pilot: str
    group: str
    created_offset: float
    deleted_offset: float
    #: The UCID the pilot name resolved to at the recording's own time. ``None`` when it cannot be
    #: resolved — an AI name, a nick two UCIDs carried, or a name no table knows.
    player_ucid: str | None = None


@dataclass(slots=True)
class BackfillRow:
    """An indexed recording whose aircraft still carry no UCID: what re-resolving it needs.

    The stored pilot names are enough, so the file is never read again for a backfill.
    """

    recording_id: int
    reference_time: datetime
    #: The wall clock the file was written, when the ACMI carried a ``RecordingTime``.
    recording_time: datetime | None = None
    names: list[str] = field(default_factory=list)


@dataclass(slots=True)
class CheckpointRow:
    """One stored checkpoint: the object state at a frame, and the file it is valid for.

    ``marker`` is the frame header exactly as the file carries it, the anchor the reader searches
    for; ``state`` is the ``zlib`` payload of :func:`core.tacview.checkpoint.pack`.
    """

    offset_seconds: float
    marker: str
    state: bytes
    source_size: int
    source_fingerprint: str


@dataclass(slots=True)
class RecordingRow:
    file: FileInfo
    title: str | None
    reference_time: datetime
    recording_time: datetime | None
    duration: float
    data_source: str | None
    data_recorder: str | None
    aircraft: list[AircraftRow] = field(default_factory=list)
    checkpoints: list[CheckpointRow] = field(default_factory=list)


def recorded_at(row: BackfillRow | RecordingRow) -> datetime:
    """The wall clock of a recording: its ``RecordingTime``, or its ``ReferenceTime`` when the ACMI
    carried none.

    Reference time is the recording's own time zero, and a mission that ships its own date sets it to
    that mission's clock. Resolving a pilot name at that moment would look in the wrong era, so every
    time-based lookup uses this instead.
    """
    return row.recording_time or row.reference_time


@dataclass(slots=True)
class SyncResult:
    scanned: int = 0
    written: int = 0
    removed: int = 0
    failed: int = 0
    #: Recordings this pass stored a checkpoint set for; ``0`` when the instance records none.
    checkpoints: int = 0
    #: Recordings the pass did not get to before its budget ran out; the next pass continues.
    pending: int = 0
    #: Checkpoint re-indexes the pass did not get to before :data:`BACKFILL_BUDGET` ran out; the
    #: next pass continues, and a deferred re-index is never lost work — its rows are already stored.
    deferred: int = 0

    @property
    def truncated(self) -> bool:
        return self.pending > 0 or self.deferred > 0


@dataclass(slots=True)
class Root:
    """One export directory to scan, and the interval that applies to it."""

    path: str
    #: The DCS server name of the instance that owns the directory, never the instance key; ``None``
    #: when several instances share the directory or the name is unknown.
    server_name: str | None
    minutes: int
    #: Minutes between two checkpoints of a recording here; ``0`` records none.
    checkpoint_minutes: int = DEFAULT_CHECKPOINT_MINUTES


class Store(Protocol):
    """The SQL calls the index needs, so a pass can run against a stub.

    Every call is scoped by the export directory the pass scanned: one node can serve several
    instances, each with its own directory.
    """

    async def known(self, node_name: str, root: str) -> dict[str, tuple[int, float]]: ...

    async def attribute(self, node_name: str, root: str, server_name: str | None) -> None: ...

    async def put(self, node_name: str, root: str, server_name: str | None,
                  row: RecordingRow, aliases: Sequence[str] = ()) -> None: ...

    async def forget(self, node_name: str, root: str, paths: Sequence[str]) -> None: ...

    async def ucids_available(self) -> bool: ...

    async def resolve(self, at: datetime, names: Sequence[str]) -> dict[str, str]: ...

    async def unresolved(self, node_name: str, root: str,
                         skip: Sequence[str] = ()) -> list[BackfillRow]: ...

    async def attach(self, recording_id: int, ucids: Mapping[str, str]) -> None: ...

    async def uncheckpointed(self, node_name: str, root: str,
                             minimum_seconds: float) -> list[str]: ...


#: A pilot name at a moment T: ``players_hist`` keeps the OLD name with ``time = last_seen``, so the
#: name in force at T is the earliest hist row of that UCID at or after T; a UCID with no such row
#: is still on ``players``. A hist row with no time carries nothing to compare and is skipped.
_RESOLVE_SQL = """
WITH changed AS (
  SELECT DISTINCT ON (ucid) ucid, name FROM players_hist
  WHERE time IS NOT NULL AND time >= %(t)s ORDER BY ucid, time),
stable AS (
  SELECT p.ucid, p.name FROM players p
  WHERE NOT EXISTS (SELECT 1 FROM players_hist h
                    WHERE h.ucid = p.ucid AND h.time IS NOT NULL AND h.time >= %(t)s))
SELECT ucid, name FROM (SELECT * FROM changed UNION ALL SELECT * FROM stable) x
WHERE x.name = ANY(%(names)s)
"""

#: The recordings of this root whose aircraft were indexed before UCIDs existed.
_UNRESOLVED_SQL = """
SELECT r.id, r.reference_time, r.recording_time, a.pilot
  FROM tacview_aircraft a
  JOIN tacview_recordings r ON r.id = a.recording_id
 WHERE r.node_name = %s AND r.root = %s
   AND a.player_ucid IS NULL AND a.pilot <> ''
   AND r.path <> ALL(%s)
 ORDER BY r.id, a.pilot
"""

#: The player tables belong to the mission plugin: an installation without it has neither, and a
#: statement naming them would fail there. Probed so the pass can skip resolution instead.
_PLAYERS_SQL = "SELECT to_regclass('players'), to_regclass('players_hist')"

#: The column probe: an agent whose database has not been migrated yet has no place to write a UCID.
_UCID_COLUMN_SQL = """
SELECT 1 FROM information_schema.columns
 WHERE table_name = 'tacview_aircraft' AND column_name = 'player_ucid'
"""

#: The checkpoint table probe: an install that has not run ``update_v3.1.sql`` has no place to write
#: a checkpoint, and its pass then records none instead of failing.
_CHECKPOINTS_SQL = "SELECT to_regclass('tacview_checkpoints')"

#: The whole checkpoint set of one recording is rewritten, never patched: the rows are a function of
#: the file, and a file is read once per pass.
_CHECKPOINTS_DELETE_SQL = "DELETE FROM tacview_checkpoints WHERE recording_id = %s"

_CHECKPOINTS_INSERT_SQL = """
INSERT INTO tacview_checkpoints
    (recording_id, offset_seconds, marker, state, source_size, source_fingerprint)
VALUES (%s, %s, %s, %s, %s, %s)
"""

#: The stored recordings of this root whose checkpoint set is empty although they are long enough to
#: carry one: indexed before the checkpoint table existed, or with the feature switched off.
_UNCHECKPOINTED_SQL = """
SELECT r.path FROM tacview_recordings r
 WHERE r.node_name = %s AND r.root = %s
   AND r.duration >= %s
   AND NOT EXISTS (SELECT 1 FROM tacview_checkpoints c WHERE c.recording_id = r.id)
"""


class IndexStore:
    """``Store`` over a psycopg async connection."""

    def __init__(self, conn):
        self._conn = conn
        #: Whether ``players``/``players_hist`` exist, ``None`` until the first resolution of the
        #: pass probes them. A store lives one pass, so a plugin installed later is found next pass.
        self._players_ready: bool | None = None
        #: Whether ``tacview_checkpoints`` exists, ``None`` until a row carrying checkpoints is
        #: written. A pass that writes none never asks.
        self._checkpoints_ready: bool | None = None

    async def known(self, node_name: str, root: str) -> dict[str, tuple[int, float]]:
        cursor = await self._conn.execute(
            "SELECT path, size, mtime FROM tacview_recordings WHERE node_name = %s AND root = %s",
            (node_name, root))
        return {row[0]: (row[1], row[2]) for row in await cursor.fetchall()}

    async def attribute(self, node_name: str, root: str, server_name: str | None) -> None:
        # ``sync`` skips a file whose size and mtime did not change, so only a statement can carry this
        # pass's name onto the rows already stored. ``IS DISTINCT FROM`` makes the NULL of a shared
        # directory rewrite rows that still carry a name, and makes a pass that changes nothing write
        # nothing.
        await self._conn.execute("""
            UPDATE tacview_recordings
               SET server_name = %s
             WHERE node_name = %s AND root = %s
               AND server_name IS DISTINCT FROM %s
        """, (server_name, node_name, root, server_name))

    async def put(self, node_name: str, root: str, server_name: str | None,
                  row: RecordingRow, aliases: Sequence[str] = ()) -> None:
        # A directory shared by two instances stays one set of rows: the key is the file, and
        # server_name is NULL for such a directory (the ``roots()`` rule), never an instance name.
        recording_id = None
        if aliases:
            # the sortie is already stored under another of its members: its row moves onto this
            # path, so the id a visitor holds still names the recording
            recording_id = await self._rename_onto(node_name, root, server_name, row, aliases)
        if recording_id is None:
            cursor = await self._conn.execute("""
                INSERT INTO tacview_recordings AS r
                    (node_name, server_name, root, path, size, mtime, title, reference_time,
                     recording_time, duration, data_source, data_recorder)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (node_name, root, path) DO UPDATE SET
                    server_name = EXCLUDED.server_name, size = EXCLUDED.size, mtime = EXCLUDED.mtime,
                    title = EXCLUDED.title, reference_time = EXCLUDED.reference_time,
                    recording_time = EXCLUDED.recording_time, duration = EXCLUDED.duration,
                    data_source = EXCLUDED.data_source, data_recorder = EXCLUDED.data_recorder,
                    indexed_at = (NOW() AT TIME ZONE 'utc')
                RETURNING id
            """, (node_name, server_name, root, row.file.path, row.file.size, row.file.mtime,
                  row.title, row.reference_time, row.recording_time, row.duration, row.data_source,
                  row.data_recorder))
            recording_id = (await cursor.fetchone())[0]
        await self._conn.execute("DELETE FROM tacview_aircraft WHERE recording_id = %s",
                                 (recording_id,))
        if row.aircraft:
            # executemany lives on the CURSOR, not on the connection
            async with self._conn.cursor() as cursor:
                await cursor.executemany("""
                    INSERT INTO tacview_aircraft
                        (recording_id, object_id, type, name, pilot, player_ucid, group_name,
                         created_offset, deleted_offset)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, [(recording_id, a.object_id, a.type, a.name, a.pilot, a.player_ucid, a.group,
                       a.created_offset, a.deleted_offset) for a in row.aircraft])
        await self._put_checkpoints(recording_id, row.checkpoints)

    async def _put_checkpoints(self, recording_id: int,
                               checkpoints: Sequence[CheckpointRow]) -> None:
        """Rewrite this recording's whole checkpoint set, or nothing when the table is absent.

        The delete and the insert travel in the transaction the caller already opened for the
        recording row and its aircraft, so a cancelled pass leaves either all of them or none. A row
        that carries no checkpoint touches neither: an instance with ``checkpoint_minutes: 0`` (or
        an install that never migrated) never reads this table.
        """
        if not checkpoints or not await self._checkpoints_present():
            return
        await self._conn.execute(_CHECKPOINTS_DELETE_SQL, (recording_id,))
        async with self._conn.cursor() as cursor:
            await cursor.executemany(_CHECKPOINTS_INSERT_SQL,
                                     [(recording_id, checkpoint.offset_seconds, checkpoint.marker,
                                       checkpoint.state, checkpoint.source_size,
                                       checkpoint.source_fingerprint)
                                      for checkpoint in checkpoints])

    async def _checkpoints_present(self) -> bool:
        """Whether the plugin's checkpoint table exists. Probed once per store, so one pass asks once.

        The service scans nothing until the Tacview plugin's migration has committed, so a pass
        never runs against a missing table; the probe is the guard for a table dropped underneath a
        running pass, and it is silent.
        """
        if self._checkpoints_ready is None:
            cursor = await self._conn.execute(_CHECKPOINTS_SQL)
            row = await cursor.fetchone()
            self._checkpoints_ready = bool(row and row[0])
        return self._checkpoints_ready

    async def _rename_onto(self, node_name: str, root: str, server_name: str | None,
                           row: RecordingRow, aliases: Sequence[str]) -> int | None:
        """Move the stored row of this sortie onto ``row.file.path`` and return its id.

        One sortie keeps one row: when several of its members were indexed, the OLDEST id survives
        and the newer rows are deleted first (their aircraft go with them through the foreign key).
        Every column the insert sets is rewritten, so a renamed row is exactly what a fresh insert
        would have stored. ``None`` means no row of the sortie is stored, or the survivor already
        carries the new path — the insert then upserts it in place.
        """
        cursor = await self._conn.execute(
            "SELECT id FROM tacview_recordings"
            " WHERE node_name = %s AND root = %s AND path = ANY(%s::text[])"
            " ORDER BY id", (node_name, root, [row.file.path, *aliases]))
        ids = [answer[0] for answer in await cursor.fetchall()]
        if not ids:
            return None
        for stale in ids[1:]:
            await self._conn.execute("DELETE FROM tacview_recordings WHERE id = %s", (stale,))
        cursor = await self._conn.execute("""
            UPDATE tacview_recordings
               SET server_name = %s, path = %s, size = %s, mtime = %s, title = %s,
                   reference_time = %s, recording_time = %s, duration = %s, data_source = %s,
                   data_recorder = %s, indexed_at = (NOW() AT TIME ZONE 'utc')
             WHERE node_name = %s AND root = %s AND path = ANY(%s::text[])
            RETURNING id
        """, (server_name, row.file.path, row.file.size, row.file.mtime, row.title,
              row.reference_time, row.recording_time, row.duration, row.data_source,
              row.data_recorder, node_name, root, list(aliases)))
        answer = await cursor.fetchone()
        return answer[0] if answer else None

    async def forget(self, node_name: str, root: str, paths: Sequence[str]) -> None:
        await self._conn.execute(
            "DELETE FROM tacview_recordings WHERE node_name = %s AND root = %s AND path = ANY(%s)",
            (node_name, root, list(paths)))

    async def ucids_available(self) -> bool:
        cursor = await self._conn.execute(_UCID_COLUMN_SQL)
        return await cursor.fetchone() is not None

    async def resolve(self, at: datetime, names: Sequence[str]) -> dict[str, str]:
        if not names:
            return {}
        if not await self._players_present():
            # the same answer as a name no table knows: the recording still indexes, its aircraft
            # keep an empty UCID
            return {}
        cursor = await self._conn.execute(_RESOLVE_SQL, {"t": at, "names": list(names)})
        carried: dict[str, set[str]] = {}
        for ucid, name in await cursor.fetchall():
            if ucid and name:
                carried.setdefault(name, set()).add(ucid)
        # a name more than one UCID carried resolves to nothing: a wrong UCID is worse than none
        return {name: next(iter(ucids)) for name, ucids in carried.items() if len(ucids) == 1}

    async def _players_present(self) -> bool:
        """Whether the mission plugin's player tables exist. Probed once per store, so one pass
        asks once; a missing table answers exactly like a name no table knows."""
        if self._players_ready is None:
            cursor = await self._conn.execute(_PLAYERS_SQL)
            row = await cursor.fetchone()
            self._players_ready = bool(row and row[0] and row[1])
            if not self._players_ready:
                _note_missing_players()
        return self._players_ready

    async def unresolved(self, node_name: str, root: str,
                         skip: Sequence[str] = ()) -> list[BackfillRow]:
        cursor = await self._conn.execute(_UNRESOLVED_SQL, (node_name, root, list(skip)))
        rows: dict[int, BackfillRow] = {}
        for recording_id, reference_time, recording_time, pilot in await cursor.fetchall():
            entry = rows.get(recording_id)
            if entry is None:
                entry = rows[recording_id] = BackfillRow(recording_id=recording_id,
                                                         reference_time=reference_time,
                                                         recording_time=recording_time)
            if pilot not in entry.names:
                entry.names.append(pilot)
        return list(rows.values())

    async def attach(self, recording_id: int, ucids: Mapping[str, str]) -> None:
        # only the rows that still carry no UCID: a resolved row is never rewritten
        if not ucids:
            return
        async with self._conn.cursor() as cursor:
            await cursor.executemany("""
                UPDATE tacview_aircraft SET player_ucid = %s
                 WHERE recording_id = %s AND player_ucid IS NULL AND pilot = %s
            """, [(ucid, recording_id, name) for name, ucid in ucids.items()])

    async def uncheckpointed(self, node_name: str, root: str,
                             minimum_seconds: float) -> list[str]:
        """The stored paths of this root that carry no checkpoint row, but are long enough to.

        ``minimum_seconds`` is one checkpoint interval. A recording shorter than that never reaches
        an interval boundary, so it can carry no checkpoint however often it is read: offering it
        would re-read it on every pass for ever, and it is left out here instead.

        A database without ``tacview_checkpoints`` answers nothing, exactly like a library that has
        no checkpoint to store.
        """
        if not await self._checkpoints_present():
            return []
        cursor = await self._conn.execute(_UNCHECKPOINTED_SQL,
                                         (node_name, root, minimum_seconds))
        return [row[0] for row in await cursor.fetchall()]


# --------------------------------------------------------------------------- #
# Directory scan


#: The suffixes a Tacview recording is written with, longest first: ``.zip.acmi`` is the packed
#: recording, ``.txt.acmi`` the text member (or DCS's live telemetry export) of the SAME sortie, and
#: ``.acmi`` the plain recording. The stem is what is left once one of them is stripped. A packed
#: recording the recorder has not closed yet is not an archive: :func:`zip_closed` tells the two
#: apart, and :func:`_one_per_sortie` ranks an open one below the text member.
RECORDING_SUFFIXES: tuple[str, ...] = (".zip.acmi", ".txt.acmi", ".acmi")

#: Which of one sortie's files is indexed when several are on disk: a plain recording first, then the
#: packed one, and the text member only when it is all there is. They describe the same flight, and
#: the library must show it once. A packed recording whose archive is not closed yet ranks BELOW the
#: text member: the open file is not an archive, and the text member is what Tacview can open.
SUFFIX_PREFERENCE: tuple[str, ...] = (".acmi", ".zip.acmi", ".txt.acmi")

def _recording_suffix(name: str) -> str:
    """The suffix *name* ends with, or ``''`` — the recording's own, not just ``.acmi``."""
    lowered = name.lower()
    for suffix in RECORDING_SUFFIXES:
        if lowered.endswith(suffix):
            return suffix
    return ""


def _one_per_sortie(found: list[FileInfo], base: str | Path) -> list[FileInfo]:
    """One file per sortie: ``X.zip.acmi`` and ``X.txt.acmi`` in one directory are the same flight.

    DCS writes the packed recording and its text member side by side, and an extraction (or a live
    telemetry export) can leave both behind. Indexing both lists one flight twice — same mission, same
    date, two rows — so the directory offers ONE of them, chosen by :data:`SUFFIX_PREFERENCE` with one
    exception: a packed recording whose archive is not closed yet (:func:`zip_closed`) ranks below the
    text member, because the open file is not an archive and the text member is what Tacview opens. An
    open packed recording on its own is still offered — it reads through its member's local header,
    though the download stays unopenable until the recording closes. The others are not deleted and are
    not forgotten: when the chosen file goes away, the next pass indexes the one that is left.

    ``base`` is the directory the relative paths are resolved against.
    """
    groups: dict[tuple[str, str], list[FileInfo]] = {}
    for info in found:
        suffix = _recording_suffix(info.path)
        stem = info.path[: -len(suffix)] if suffix else info.path
        groups.setdefault((os.path.dirname(stem), stem), []).append(info)
    order = {suffix: rank for rank, suffix in enumerate(SUFFIX_PREFERENCE)}

    def preference(info: FileInfo) -> tuple[int, str]:
        suffix = _recording_suffix(info.path)
        rank = order.get(suffix, len(order))
        if suffix == ".zip.acmi" and not zip_closed(Path(base) / info.path):
            rank = len(order)
        return rank, info.path

    kept: list[FileInfo] = []
    for members in groups.values():
        if len(members) == 1:
            kept.extend(members)
            continue
        kept.append(min(members, key=preference))
    return kept


def _sortie_siblings(path: str) -> list[str]:
    """The other names a file's sortie can be stored under: the same stem, the other suffixes.

    ``a/X.txt.acmi`` → ``["a/X.zip.acmi", "a/X.acmi"]``. The paths are relative and '/'-separated,
    so the stem is a string operation and never an ``os.path`` one.
    """
    suffix = _recording_suffix(path)
    if not suffix:
        return []
    stem = path[: -len(suffix)]
    return [stem + other for other in RECORDING_SUFFIXES if other != suffix]


def _stale_siblings(known: Mapping[str, tuple[int, float]], info: FileInfo) -> list[str]:
    """The stored paths of this file's sortie that are not this file: a rename is waiting.

    One member of a sortie is present at a time, so a row carrying another member's path is the
    recording stored under the file that went away — the pass re-reads this one and moves the row.
    """
    return [path for path in _sortie_siblings(info.path) if path in known]


def list_directory(root: str | Path) -> list[FileInfo]:
    """Every non-empty ``*.acmi`` below ``root`` — ``*.zip.acmi`` included — sorted by path.

    One file per sortie: a ``.zip.acmi`` and the ``.txt.acmi`` of the same name are one recording
    (:func:`_one_per_sortie`). An unclosed ``.zip.acmi`` is passed over for its text member until the
    archive is finished, since an open zip is not an archive yet.
    """
    base = Path(root)
    if not base.is_dir():
        return []
    found: list[FileInfo] = []

    def walk_error(ex: OSError) -> None:
        # os.walk swallows this by default, which turns "the bot cannot read the directory" into
        # "the directory is empty" with no line anywhere
        log.warning(f"Tacview index: cannot read {ex.filename or base}: {ex.strerror or ex}")

    for dirpath, _dirnames, filenames in os.walk(base, onerror=walk_error):
        for name in filenames:
            if not name.lower().endswith(".acmi"):
                continue
            full = os.path.join(dirpath, name)
            try:
                stat = os.stat(full)
            except OSError:
                continue
            if stat.st_size == 0:
                continue
            relative = os.path.relpath(full, base).replace(os.sep, "/")
            found.append(FileInfo(path=relative, size=stat.st_size, mtime=stat.st_mtime))
    found.sort(key=lambda info: info.path)
    return _one_per_sortie(found, base)


def has_entries(path: str | Path) -> bool:
    """Whether a directory holds anything at all — the difference between "no recordings" and
    "the bot cannot see into it"."""
    try:
        with os.scandir(path) as entries:
            return any(True for _ in entries)
    except OSError:
        return False


def zero_byte_recordings(root: str | Path) -> list[str]:
    """``*.acmi`` files of size 0 below ``root``: a name the recorder has created and not written to.

    ``list_directory`` drops them, because a file that holds nothing cannot be indexed — which made
    a directory full of them look exactly like a directory the index never visited.
    """
    base = Path(root)
    if not base.is_dir():
        return []
    empty: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(base):
        for name in filenames:
            if not name.lower().endswith(".acmi"):
                continue
            full = os.path.join(dirpath, name)
            try:
                if os.stat(full).st_size == 0:
                    empty.append(os.path.relpath(full, base).replace(os.sep, "/"))
            except OSError:
                continue
    empty.sort()
    return empty


def _time(properties: Mapping[str, str], key: str) -> datetime | None:
    value = properties.get(key)
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1]
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def fingerprint_file(path: str | Path) -> str:
    """SHA-1 of the first :data:`FINGERPRINT_BYTES` bytes of a file, in lowercase hex.

    The prefix is the ACMI preamble, which carries the recording's own ``ReferenceTime`` and
    ``Title``: two recordings of the same length do not share it. :func:`fingerprint_file` is what
    the index writes and what a reader compares against the stored file before trusting a checkpoint.
    """
    with open(path, "rb") as handle:
        return hashlib.sha1(handle.read(FINGERPRINT_BYTES)).hexdigest()


def read_recording(info: FileInfo, root: str | Path, *,
                   checkpoint_minutes: int = 0) -> RecordingRow:
    """Parse one file into its row, using ``scan()`` for header, tracks and frame span.

    ``checkpoint_minutes`` above zero also snapshots the accumulated object state at each interval
    boundary; the row then carries one :class:`CheckpointRow` per boundary. The state is packed
    inside the callback, because it is the live dict of the pass and this is its only snapshot.
    """
    path = Path(root) / info.path
    every = checkpoint_minutes * 60.0
    checkpoints: list[CheckpointRow] = []
    fingerprint = fingerprint_file(path) if every > 0 else ""
    with open_acmi(path) as stream:
        lines = _Lines(stream)
        header = read_header(lines)

        def capture(offset: float, marker: str, state: dict[int, dict[str, str]]) -> None:
            checkpoints.append(CheckpointRow(
                offset_seconds=offset, marker=marker,
                state=pack(state, offset, marker, header.file_type, header.file_version,
                           header.reference_time),
                source_size=info.size, source_fingerprint=fingerprint))

        # ``scan()`` parses the same lines without offering the state the pass already keeps, so the
        # pass is driven here to hand it that callback
        recording = _scan(lines, header, on_checkpoint=capture if every > 0 else None, every=every)
    return RecordingRow(
        file=info,
        title=header.properties.get("Title"),
        reference_time=header.reference_time,
        recording_time=_time(header.properties, "RecordingTime"),
        duration=recording.duration,
        data_source=header.properties.get("DataSource"),
        data_recorder=header.properties.get("DataRecorder"),
        aircraft=[AircraftRow(object_id=track.id, type=track.types, name=track.name,
                              pilot=track.pilot, group=track.group,
                              created_offset=track.created_offset,
                              deleted_offset=track.deleted_offset)
                  for track in recording.tracks],
        checkpoints=checkpoints,
    )


# --------------------------------------------------------------------------- #
# Scanning and reconciliation


async def prune(store: Store, node_name: str, root: str,
                present: Sequence[FileInfo], known: Mapping[str, tuple[int, float]],
                keep: Iterable[str] = ()) -> int:
    """Delete the recordings of files that are no longer in ``present``, and return how many.

    Only the rows of ``root`` are in scope: another instance's export directory on the same node
    keeps its own recordings.

    Two kinds of stored path are not deletions. ``keep`` names the paths a write of this pass
    renamed away: those rows were moved onto another member of their sortie. And a path whose SORTIE
    has a member among ``present`` is the same recording stored under the member that went away — the
    pass that reads this member moves it. Until then the row's stored file is gone, so its DOWNLOAD
    answers the not-found document; its detail page and its id survive, which is the point. A sortie
    with no member present at all is pruned as an ordinary deletion.
    """
    present_paths = {info.path for info in present}
    renamed = set(keep)
    waiting: set[str] = set()
    for info in present:
        waiting.update(_sortie_siblings(info.path))
    retired = [path for path in known
               if path not in present_paths and path not in renamed and path not in waiting]
    if not retired:
        return 0
    await store.forget(node_name, root, retired)
    return len(retired)


async def write_rows(store: Store, node_name: str, root: str, server_name: str | None,
                     rows: Sequence[RecordingRow],
                     known: Mapping[str, tuple[int, float]] | None = None) -> list[str]:
    """Write these rows and return the stored paths they renamed away.

    A row is offered the sortie's other members that ``known`` already carries a row for, so a file
    with no stored sibling costs no extra statement.
    """
    stored = known or {}
    renamed: list[str] = []
    for row in rows:
        aliases = _stale_siblings(stored, row.file)
        await store.put(node_name, root, server_name, row, aliases=aliases)
        renamed.extend(aliases)
    return renamed


async def reconcile(store: Store, node_name: str, root: str, server_name: str | None,
                    present: Sequence[FileInfo], rows: Sequence[RecordingRow],
                    known: Mapping[str, tuple[int, float]]) -> SyncResult:
    """Write ``rows`` and delete the recordings of files that are no longer in ``present``.

    Only the rows of ``root`` are in scope: another instance's export directory on the same node
    keeps its own recordings. The writes come first, so a path they renamed away is known to the
    prune.
    """
    result = SyncResult()
    renamed = await write_rows(store, node_name, root, server_name, rows, known)
    result.written = len(rows)
    result.removed = await prune(store, node_name, root, present, known, keep=renamed)
    return result


#: Whether the missing-column warning was already logged. One warning per process, not per pass.
_ucids_missing_logged = False


def _warn_missing_ucids() -> None:
    global _ucids_missing_logged
    if _ucids_missing_logged:
        return
    _ucids_missing_logged = True
    log.warning("Tacview index: tacview_aircraft carries no player_ucid column (the Tacview plugin "
                "migrates it). The pilot name is indexed; the UCID is left empty.")


#: Whether the absent player tables were already reported. One line per process, not per pass.
_players_missing_logged = False


def _note_missing_players() -> None:
    global _players_missing_logged
    if _players_missing_logged:
        return
    _players_missing_logged = True
    log.info("Tacview index: no players/players_hist tables (the mission plugin owns them). "
             "Pilot names are indexed; the UCID is left empty until those tables exist.")


async def resolve_ucids(store: Store, row: RecordingRow) -> dict[str, str]:
    """The name→ucid map of one recording, resolved at the moment it was recorded.

    All the distinct names of one recording travel in a single statement. A name the answer leaves
    out — unknown, or carried by more than one UCID — stays ``None`` on the aircraft row.
    """
    names = sorted({aircraft.pilot for aircraft in row.aircraft if aircraft.pilot})
    if not names:
        return {}
    return await store.resolve(recorded_at(row), names)


async def backfill(store: Store, node_name: str, root: str,
                   skip: Sequence[str] = ()) -> int:
    """Re-resolve the aircraft of already indexed recordings, without reading a file again.

    Only rows whose ``player_ucid`` is still NULL are picked and only those are written, so a second
    pass over the same tree resolves nothing a first one already did. Returns how many recordings
    were written.
    """
    written = 0
    for entry in await store.unresolved(node_name, root, skip):
        ucids = await store.resolve(recorded_at(entry), entry.names)
        if not ucids:
            continue
        await store.attach(entry.recording_id, ucids)
        written += 1
    return written


async def sync(store: Store, root: str | Path, *, node_name: str, server_name: str | None,
               checkpoint_minutes: int = 0,
               read: Callable[[FileInfo, str | Path], RecordingRow] = read_recording,
               unreadable: dict[tuple[str, str], tuple[int, float]] | None = None,
               now: float | None = None,
               progress: Callable[[int, int], None] | None = None,
               budget: float | None = None,
               backfill_budget: float | None = None,
               commit: Callable[[], Awaitable[None]] | None = None) -> SyncResult:
    """One pass: list, parse the new or changed files, reconcile, and report what it did.

    ``root`` is recorded with every row, so rows of two export directories on one node stay apart.
    The pilot names of each parsed recording are resolved to UCIDs before it is written, and the
    recordings already indexed without one are re-resolved from their stored names.

    ``checkpoint_minutes`` above zero also re-reads the stored recordings of this root that carry no
    checkpoint: the read itself is what stores their checkpoint set, so each of them is read ONCE
    and skipped from the next pass on. ``0`` re-reads none of them — an instance that records no
    checkpoint would pay a full pass over its library for no row.

    Those re-index reads are charged to ``backfill_budget`` (default :data:`BACKFILL_BUDGET`), never
    to ``budget``: a file that is new or changed keeps the pass's general budget, and only a file read
    because it carries no checkpoint is a backfill read. When the backfill budget is spent the pass
    stops reading and returns those reads as ``deferred``; the next tick continues. Between two
    consecutive backfill reads the pass awaits :data:`BACKFILL_PAUSE`, so the event loop services the
    tasks it holds while the corpus is re-read.

    ``unreadable`` remembers a file that could not be read by its ``(size, mtime)``, so a broken export
    is reported once and skipped until it changes instead of warning on every pass.

    ``progress`` is called with ``(done, total)`` as the pass walks the files: an export directory of
    a few hundred recordings is gigabytes of ACMI and the first pass over it is long enough that
    silence looks like a fault. It is only called when the pass has at least :data:`PROGRESS_EVERY`
    files of backlog to parse — a re-scan that finds everything already indexed reads nothing and
    must not report files it merely walked past.
    """
    directory = Path(os.path.abspath(os.fspath(root)))
    if not directory.is_dir():
        # a missing export directory is not an empty one: keep the index rather than prune it
        log.warning(f"Tacview export directory {directory} is not available, index left untouched.")
        return SyncResult()
    root = str(directory)
    # the rows already stored are named after this pass, not left as an earlier pass or an earlier
    # instance name wrote them: an unchanged file is never rewritten
    await store.attribute(node_name, root, server_name)
    seen = {} if unreadable is None else unreadable
    moment = time.time() if now is None else now
    present = list_directory(root)
    known = await store.known(node_name, root)
    #: the stored recordings of this root that carry no checkpoint: read once by this pass, because
    #: the read stores their checkpoint set and the next pass finds them complete
    uncheckpointed: set[str] = set()
    if checkpoint_minutes > 0:
        uncheckpointed = set(await store.uncheckpointed(node_name, root,
                                                        checkpoint_minutes * 60.0))
    rows: list[RecordingRow] = []
    failed = 0
    total = len(present)
    pending = 0
    deferred = 0
    reads = 0
    written = 0
    stored = 0
    has_ucids = await store.ucids_available()

    def changed(info: FileInfo) -> bool:
        """Whether this file is new or changed since the index last saw it."""
        return (known.get(info.path) != (info.size, info.mtime)
                or bool(_stale_siblings(known, info)))

    #: the files this pass reads only because they carry no checkpoint: unchanged and already
    #: indexed, so a read of them is a backfill and is charged to the backfill budget
    reindex = {info.path for info in present
               if info.path in uncheckpointed and not changed(info)}
    #: the files this pass intends to parse; the rest are already indexed and are skipped below
    needs_read = [info.path for info in present
                  if changed(info) or info.path in uncheckpointed]
    backlog = len(needs_read)
    if has_ucids:
        # a file this pass parses again gets its UCIDs from its own contents, so the backfill skips
        # exactly those and leaves the rest of the directory alone
        await backfill(store, node_name, root, needs_read)
    else:
        _warn_missing_ucids()

    #: the paths a write of this pass renamed away: the prune must not read them as deletions
    renamed: set[str] = set()

    async def flush() -> int:
        """Resolve and write the rows read so far, then commit them.

        A pass over gigabytes of ACMI can be cancelled by the watchdog or by a shutdown; the rows
        already read must survive that, which they only do if they are committed as they go.
        """
        nonlocal rows, stored
        if not rows:
            return 0
        if has_ucids:
            for pending_row in rows:
                ucids = await resolve_ucids(store, pending_row)
                for aircraft in pending_row.aircraft:
                    aircraft.player_ucid = ucids.get(aircraft.pilot)
        if checkpoint_minutes > 0:
            stored += sum(1 for pending_row in rows if pending_row.checkpoints)
        count = len(rows)
        renamed.update(await write_rows(store, node_name, root, server_name, rows, known))
        rows = []
        if commit is not None:
            await commit()
        return count
    started = time.monotonic()
    #: the moment the first backfill read of this pass began; ``None`` until one is taken. The
    #: backfill budget is measured against this, never against the pass's general clock.
    backfill_started: float | None = None
    backfill_limit = BACKFILL_BUDGET if backfill_budget is None else backfill_budget
    last_backfill = False
    for index, info in enumerate(present, start=1):
        # only a pass with a real backlog of files to parse is long enough to need a heartbeat: a
        # re-scan that finds everything indexed reads nothing and returns in a second, so a line
        # counting the files it walked past would report work that never happened.
        if progress and backlog >= PROGRESS_EVERY and index % PROGRESS_EVERY == 0:
            progress(index, total)
        backfill_read = info.path in reindex
        if not backfill_read and not changed(info) and info.path not in uncheckpointed:
            continue
        if seen.get((root, info.path)) == (info.size, info.mtime):
            continue
        if backfill_read:
            if backfill_started is None:
                backfill_started = time.monotonic()
            else:
                if time.monotonic() - backfill_started > backfill_limit:
                    # the re-read of an already indexed corpus is capped so it never owns a pass the
                    # report renderer shares: stop here and let the tick come back
                    deferred = sum(1 for later in present[index - 1:] if later.path in reindex)
                    written += await flush()
                    break
                if last_backfill:
                    await asyncio.sleep(BACKFILL_PAUSE)
        elif budget and reads and time.monotonic() - started > budget:
            # the first pass over a large export directory is measured in gigabytes: stop at the
            # budget and continue on the next pass, the rows written so far are never read again
            pending = total - (index - 1)
            written += await flush()
            break
        last_backfill = backfill_read
        reads += 1
        try:
            row = await asyncio.to_thread(read, info, root)
        except Exception as ex:
            failed += 1
            first = (root, info.path) not in seen
            seen[(root, info.path)] = (info.size, info.mtime)
            if moment - info.mtime < WRITING_GRACE:
                # an export the recorder has not finished: it is retried as soon as the file changes.
                # The FIRST failure is reported, though — a file that never becomes readable while it
                # is being written looks exactly like an index that is not running at all.
                if first:
                    log.warning(f"Tacview recording {info.path} cannot be read yet: {ex}")
                else:
                    log.debug(f"Tacview recording {info.path} is not readable yet: {ex}")
            else:
                log.warning(f"Skipped Tacview recording {info.path}: {ex}")
            continue
        seen.pop((root, info.path), None)
        rows.append(row)
        if len(rows) >= FLUSH_EVERY:
            written += await flush()
    written += await flush()
    removed = await prune(store, node_name, root, present, known, keep=renamed)
    if commit is not None:
        await commit()
    return SyncResult(scanned=len(present), written=written, removed=removed, failed=failed,
                      checkpoints=stored, pending=pending, deferred=deferred)


# --------------------------------------------------------------------------- #
# Configuration


def export_path(node_locals: Mapping[str, Any], instance_locals: Mapping[str, Any],
                default: str | None = None) -> str:
    """The Tacview export directory: instance override, node default, installation default."""
    config = (dict(node_locals.get("extensions", {}).get("Tacview", {})) |
              dict(instance_locals.get("extensions", {}).get("Tacview", {})))
    if "tacviewExportPath" in config:
        return config["tacviewExportPath"]
    if default is not None:
        return default
    from extensions.tacview import TACVIEW_DEFAULT_DIR
    return TACVIEW_DEFAULT_DIR


def instance_settings(config: Mapping[str, Any], node_name: str,
                      instance_name: str) -> dict:
    """One instance's effective service settings: ``DEFAULT`` under this node's block.

    Read from the service's own document, never through ``get_config(server)``: the instance may be
    stopped, and then there is no ``Server`` to hand over. Merged the way ``get_config`` merges it,
    so a ``DEFAULT`` block reaches an instance that has no block of its own.
    """
    node_block = config.get(node_name, config)
    specific = node_block.get(instance_name) if isinstance(node_block, Mapping) else None
    if not isinstance(specific, Mapping):
        specific = {}
    default = config.get(DEFAULT_TAG) or {}
    return dict(deep_merge(dict(default), dict(specific)))


def _minutes(settings: Mapping[str, Any]) -> int:
    block = settings["index"] if isinstance(settings["index"], Mapping) else {}
    minutes = block.get("minutes", DEFAULT_MINUTES)
    try:
        return max(1, int(minutes))
    except (TypeError, ValueError):
        return DEFAULT_MINUTES


def _checkpoint_minutes(settings: Mapping[str, Any]) -> int:
    """Minutes between two checkpoints of a recording here: ``0`` when the instance disabled them.

    Unlike :func:`_minutes`, ``0`` is a meaningful value and not clamped away: it turns the feature
    off, which writes no row and reads none.
    """
    block = settings["index"] if isinstance(settings["index"], Mapping) else {}
    minutes = block.get("checkpoint_minutes", DEFAULT_CHECKPOINT_MINUTES)
    try:
        return max(0, int(minutes))
    except (TypeError, ValueError):
        return DEFAULT_CHECKPOINT_MINUTES


def roots(config: Mapping[str, Any], node_name: str, node_locals: Mapping[str, Any],
          instances: Mapping[str, Any]) -> list[Root]:
    """Every distinct export directory this node indexes, with the interval that applies to it.

    An instance is indexed when its block carries ``index`` and its export directory resolves. Two
    instances naming the same directory share one scan: the shortest scan interval wins, the rows are
    named after the owning instance's DCS server name only when exactly one owns the directory, and
    the LONGEST checkpoint interval is kept — a shared directory's rows are one set, and one
    instance's ``checkpoint_minutes: 0`` must not record checkpoints for another's clips.
    """
    owners: dict[str, list[tuple[str, int, str | None, int]]] = {}
    for name in sorted(instances):
        settings = instance_settings(config, node_name, name)
        if "index" not in settings:
            continue
        instance = instances[name]
        path = export_path(node_locals, getattr(instance, "locals", None) or {})
        if not path or not path.strip():
            continue
        resolved = str(Path(os.path.abspath(os.path.expandvars(path))))
        # the DCS server name, not the instance key: the site's replay page is scoped by the name in
        # servers.yaml. Read through ``Instance.server_name`` so a stopped instance still resolves;
        # an absent or empty name stays unattributed rather than hiding the rows under a wrong name.
        server_name = getattr(instance, "server_name", None) or None
        owners.setdefault(resolved, []).append((name, _minutes(settings),
                                                server_name, _checkpoint_minutes(settings)))
    return [
        Root(path=path,
             server_name=names[0][2] if len(names) == 1 else None,
             minutes=min(owner[1] for owner in names),
             checkpoint_minutes=max(owner[3] for owner in names))
        for path, names in sorted(owners.items())
    ]


def due(configured: Sequence[Root], next_due: Mapping[str, float], now: float) -> list[Root]:
    """The roots whose interval elapsed. A root never seen before is due at once."""
    return [root for root in configured if next_due.get(root.path, 0.0) <= now]


# --------------------------------------------------------------------------- #
# The service


@ServiceRegistry.register(plugin="tacview", depends_on=[ServiceBus])
class TacviewService(Service):

    def __init__(self, node):
        super().__init__(node=node, name="Tacview")
        #: ``{root: monotonic deadline}`` — the interval of each directory is kept per root.
        self._next_due: dict[str, float] = {}
        #: ``{(root, path): (size, mtime)}`` of a file that could not be read: skipped, silently, until
        #: the file changes. Without it a permanently broken export is warned about on every pass.
        self._unreadable: dict[tuple[str, str], tuple[int, float]] = {}
        self._tables_ready = False
        self._tables_logged = False
        #: Whether the "nothing to scan" warning was already logged: once, not every minute.
        self._empty_logged = False
        #: Directories already reported empty, so the line appears once and not on every pass.
        self._empty_roots: set[str] = set()
        #: Directories already seen by a pass, for the one "first pass" line per start.
        self._first_seen: set[str] = set()
        #: Whether the scheduler has ticked at all, for the one "scheduler running" line per start.
        self._ticked = False
        #: Whether the waiting-for-the-migration line was already logged, so it appears once per wait.
        self._waiting_logged = False
        #: set when no site offers the replays page: nothing is scanned and nothing scheduled.
        self._idle = False

    async def start(self, *args, **kwargs):
        await super().start()
        if page_offered(self.node.config_dir, "replays") is False:
            self._idle = True
            self.log.debug("Tacview index: no enabled site offers the replays page - the service "
                           "stays idle. Add 'replays' to a site's menu to index recordings.")
            return
        if not self.locals:
            self.log.debug("Tacview index: no services/tacview.yaml - nothing to index.")
            return
        self._report_roots()
        utils.safe_start(self.schedule)

    def _report_roots(self) -> None:
        """Name every directory this service will scan, or say that it will scan none.

        An instance without an ``index`` block is skipped by design, and a service that scans
        nothing looks exactly like an index that has stopped working: nothing is written and no
        line appears anywhere.
        """
        configured = roots(self.locals, self.node.name, self.node.locals, self.node.instances)
        if not configured:
            self.log.warning("Tacview index: no export directory to scan - an instance in "
                             "services/tacview.yaml needs an 'index' block. Nothing is indexed.")
            return
        for root in configured:
            self.log.debug(f"Tacview index: scanning {root.path} every {root.minutes} minute(s)")

    async def stop(self, *args, **kwargs):
        await utils.safe_cancel(self.schedule)
        await super().stop()

    @tasks.loop(minutes=TICK_MINUTES)
    async def schedule(self):
        await self.tick()

    async def tick(self) -> None:
        """One scheduler pass. Never raises: a raising task loop stops for good."""
        if getattr(self, "_idle", False):
            return
        if not self._ticked:
            self._ticked = True
            # once per start: proves the task loop itself fires, which is otherwise invisible
            self.log.debug("Tacview index: scheduler running.")
        if not self.locals:
            return
        try:
            if not await self._migrated():
                return
            configured = roots(self.locals, self.node.name, self.node.locals, self.node.instances)
            if not configured:
                if not self._empty_logged:
                    self._empty_logged = True
                    self.log.warning("Tacview index: nothing to scan - no instance in "
                                     "services/tacview.yaml carries an 'index' block.")
                return
            self._empty_logged = False
            now = time.monotonic()
            # a directory no instance names any more keeps no deadline
            configured_paths = {root.path for root in configured}
            self._next_due = {path: stamp for path, stamp in self._next_due.items()
                              if path in configured_paths}
            for root in due(configured, self._next_due, now):
                # the deadline is set before the pass, so a directory that failed waits its own
                # interval instead of being retried on every tick
                self._next_due[root.path] = now + root.minutes * 60
                try:
                    result = await asyncio.wait_for(self.scan(root), timeout=SCAN_TIMEOUT)
                    if result.truncated:
                        # the pass stopped at its budget: come back on the next tick, not in 5 minutes
                        self._next_due[root.path] = time.monotonic() + TICK_MINUTES * 60
                except asyncio.TimeoutError:
                    log.error(f"Tacview index for {root.path} did not finish within "
                              f"{SCAN_TIMEOUT:.0f} s - pass abandoned, the next one retries.")
                except Exception:
                    log.exception(f"Tacview index for {root.path} failed.")
        except Exception:
            log.exception("Tacview index tick failed; the next tick runs as scheduled.")

    async def _migrated(self) -> bool:
        """The gate: nothing is scanned until the plugin that owns the tables has migrated.

        Asked on every tick, not once, because the migration can commit between two of them: the
        first pass then begins the minute it does, with no restart. One DEBUG line names both
        versions the first time the service waits, so a waiting index never looks broken. A
        database that cannot be read yet answers "not yet" the same way.
        """
        try:
            if await self.plugin_ready():
                self._waiting_logged = False
                return True
        except Exception as ex:
            self._note_waiting(f"the database could not be read yet ({ex})")
            return False
        declared, installed = await self._versions()
        self._note_waiting(f"the plugin declares {declared or 'no version'}, the database has "
                           f"{installed or 'no row'}")
        return False

    def _note_waiting(self, state: str) -> None:
        """Log the wait once, and stay silent on every later tick of the same wait."""
        if self._waiting_logged:
            return
        self._waiting_logged = True
        plugin = ServiceRegistry._plugins.get(self.__class__)
        log.debug(f"Tacview index is waiting for the {plugin} plugin to migrate: {state}. "
                  f"Nothing is scanned until the two versions match.")

    async def _versions(self) -> tuple[str | None, str | None]:
        """The plugin's declared version and the row the database holds, for the waiting line."""
        from core.plugin import declared_version

        plugin = ServiceRegistry._plugins.get(self.__class__)
        declared = declared_version(plugin) if plugin else None
        installed = None
        try:
            async with self.apool.connection() as conn:
                cursor = await conn.execute('SELECT version FROM plugins WHERE plugin = %s',
                                            (plugin,))
                row = await cursor.fetchone()
            if row:
                installed = row[0]
        except Exception:
            pass
        return declared, installed

    async def scan(self, root: Root) -> SyncResult:
        try:
            if not await self._tables_present():
                if not self._tables_logged:
                    self._tables_logged = True
                    log.warning("Tacview index tables are missing: the Tacview plugin creates "
                                "them. Indexing is skipped until they exist.")
                return SyncResult()
            async with self.apool.connection() as conn:
                first = root.path not in self._first_seen
                empty = zero_byte_recordings(root.path) if first else []
                result = await sync(IndexStore(conn), root.path, node_name=self.node.name,
                                    server_name=root.server_name, unreadable=self._unreadable,
                                    checkpoint_minutes=root.checkpoint_minutes,
                                    read=partial(read_recording,
                                                 checkpoint_minutes=root.checkpoint_minutes),
                                    progress=self._progress(root), budget=PASS_BUDGET,
                                    commit=conn.commit)
            if first and result.scanned == 0 and has_entries(root.path):
                log.warning(f"Tacview index: {root.path} holds files but no *.acmi recording - "
                            f"nothing can be indexed from it.")
            self._report(root, result, empty)
        except Exception:
            # A failed pass may be a dropped connection or a table that is gone: probe again next
            # tick instead of trusting the cached answer.
            self._tables_ready = False
            log.exception(f"Tacview index for {root.path} failed.")
            return SyncResult()
        return result

    def _progress(self, root: Root) -> Callable[[int, int], None]:
        """A progress line every :data:`PROGRESS_EVERY` files — INFO on the FIRST pass, DEBUG after.

        The first pass over an export directory of gigabytes runs for minutes, and without a line the
        difference between "working through 165 files" and "stuck" is invisible.

        Every pass after it says what it did in ONE line (`_report`), so a per-file count there is not
        a diagnostic but noise: the directory is re-scanned on every interval, the count climbs the
        same way each time, and the operator reads it as a fault. It stays available at DEBUG.

        The callback is only reached while a pass has a backlog to parse, so a restart over an
        already-indexed directory prints nothing here — that is the case an operator restarts into
        several times an evening.
        """
        level = log.debug if root.path in self._first_seen else log.info

        def report(done: int, total: int) -> None:
            level(f"Tacview index: {done}/{total} files processed from {root.path}.")
        return report

    def _report(self, root: Root, result: SyncResult, empty: Sequence[str] = ()) -> None:
        """Say what a pass did.

        Nothing but real activity reaches INFO: a pass that changed nothing, a directory that holds
        nothing and a file the recorder has only named are all DEBUG, so the log stays readable while
        the detail is still available when it is asked for.
        """
        if root.path not in self._first_seen:
            self._first_seen.add(root.path)
            summary = (f"Tacview index: first pass over {root.path}: {result.scanned} recording(s), "
                       f"{result.written} written, {result.failed} failed")
            if empty:
                summary += f", {len(empty)} of them 0 bytes"
            log.info(summary + ".")
            for name in empty:
                log.debug(f"Tacview index: {name} is 0 bytes - the recorder has created the file "
                          f"and written nothing to it yet.")
        active = result.written or result.removed
        if active:
            log.info(f"Tacview index for {root.path}: {result.written} written, "
                     f"{result.removed} removed, {result.failed} failed.")
        if result.checkpoints:
            # ONE line per pass, whichever slice of the directory it covered
            log.info(f"Tacview index: checkpoints stored for {result.checkpoints} recording(s) "
                     f"under {root.path}.")
        if result.pending:
            log.info(f"Tacview index: {result.pending} of {result.scanned} recording(s) under "
                     f"{root.path} are still to be read - continuing on the next pass.")
        if result.deferred:
            log.info(f"Tacview index: deferred {result.deferred} re-index(es) under {root.path} - "
                     f"the checkpoint backfill continues on the next pass.")
        if not active and not result.pending and not result.deferred:
            if result.failed:
                log.debug(f"Tacview index for {root.path}: {result.failed} file(s) could not be read.")
            elif result.scanned == 0 and root.path not in self._empty_roots:
                self._empty_roots.add(root.path)
                log.debug(f"Tacview index: no *.acmi recording under {root.path} - nothing to index.")

    async def _tables_present(self) -> bool:
        """Whether the plugin's tables exist. Probed again every tick while they do not, and after a
        failed pass, so a table that disappeared is noticed instead of cached as present."""
        if self._tables_ready:
            return True
        async with self.apool.connection() as conn:
            cursor = await conn.execute(
                "SELECT to_regclass('tacview_recordings'), to_regclass('tacview_aircraft')")
            row = await cursor.fetchone()
        self._tables_ready = bool(row and row[0] and row[1])
        return self._tables_ready