"""Storing the Tacview clip of an anticheat finding.

A clip is the player's whole flight in one recording, trimmed through ``core.tacview`` into a
local temp file and copied onto the server's node beside the takeoff screenshots. Collection runs
as a detached task after the confirm commits or after an on-demand request; no failure here
changes a review decision.
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from datetime import datetime, timezone
from typing import Any

from psycopg.rows import dict_row

from core import UploadStatus
from core.action_results import ActionResult
from core.actions import audit_action
from core.tacview.acmi import trim_stream
from core.tacview.transfer import (
    ACMI_POOL, DOWNLOAD_CHUNK, SEED_HEAD_BYTES, _NodeChunks, _resume_from, checkpoint_seed,
    file_path,
)

log = logging.getLogger(__name__)

#: seconds kept either side of the aircraft's flight, clamped to the recording's duration
PAD_SECONDS = 5.0
#: the evidence directory under the instance home, beside ``Screenshots/anticheat``
EVIDENCE_DIR = ("Tacview", "evidence")

_TABLE_SQL = "SELECT to_regclass(%s) AS present"
_CLIP_EXISTS_SQL = "SELECT 1 AS present FROM ac_clips WHERE flag_id = %s LIMIT 1"
_SESSION_SQL = "SELECT server_name, started, ended FROM ac_sessions WHERE id = %s"
_PLAYER_SQL = "SELECT name FROM players WHERE ucid = %s"
_MATCH_SQL = """
    SELECT r.id, r.node_name, r.root, r.path, r.duration,
           a.object_id, a.pilot, a.player_ucid, a.created_offset, a.deleted_offset
      FROM tacview_recordings r
      JOIN tacview_aircraft a ON a.recording_id = r.id
     WHERE (r.server_name = %s OR r.server_name IS NULL)
       AND COALESCE(r.recording_time, r.reference_time) < %s
       AND COALESCE(r.recording_time, r.reference_time)
           + make_interval(secs => GREATEST(r.duration, 0)) > %s
       AND (a.player_ucid = %s
            OR (a.player_ucid IS NULL AND %s <> ''
                AND LOWER(a.pilot) = LOWER(%s)))
     ORDER BY r.id, a.created_offset, a.object_id
"""
_CHECKPOINT_SQL = """
    SELECT state, source_size, source_fingerprint
      FROM tacview_checkpoints
     WHERE recording_id = %s AND offset_seconds <= %s
     ORDER BY offset_seconds DESC
     LIMIT 1
"""
_INSERT_SQL = """
    INSERT INTO ac_clips (flag_id, session_id, ucid, recording_id, path, start_s, end_s)
    VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (flag_id, recording_id) DO NOTHING
    RETURNING id
"""

#: one detached collection task per finding; a second click finds the task already running
_tasks: dict[int, asyncio.Task] = {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _fetch_all(pool: Any, statement: str, params: tuple = ()) -> list[dict]:
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(statement, tuple(params))
            return list(await cur.fetchall() or ())


async def _fetch_one(pool: Any, statement: str, params: tuple = ()) -> dict | None:
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(statement, tuple(params))
            return await cur.fetchone()


async def _table_exists(pool: Any, name: str) -> bool:
    """Whether *name* exists in this database, through ``to_regclass``."""
    row = await _fetch_one(pool, _TABLE_SQL, (name,))
    return bool(row and row.get("present"))


async def _tacview_ready(pool: Any) -> bool:
    """Both Tacview index tables are present; a missing one is a quiet skip."""
    for table in ("tacview_recordings", "tacview_aircraft"):
        if not await _table_exists(pool, table):
            log.debug("Anticheat clip: Tacview index not available (%s is missing)", table)
            return False
    return True


def _groups(rows: list[dict]) -> list[list[dict]]:
    """The matched aircraft rows grouped by recording, in the query's recording order."""
    grouped: dict[int, list[dict]] = {}
    for row in rows:
        grouped.setdefault(int(row["id"]), []).append(row)
    return list(grouped.values())


def _window(rows: list[dict]) -> tuple[float, float, dict]:
    """The flight's window in one recording and that recording's row.

    The flight starts at the earliest aircraft row's ``created_offset`` and ends at the latest
    ``deleted_offset``; a row whose deletion is not after its creation (a live aircraft) ends at
    the recording's duration. ``PAD_SECONDS`` is added on both sides and the result is clamped to
    ``[0, duration]``.
    """
    first = rows[0]
    duration = max(float(first.get("duration") or 0.0), 0.0)
    created = min(float(row.get("created_offset") or 0.0) for row in rows)
    ends = []
    for row in rows:
        created_i = float(row.get("created_offset") or 0.0)
        deleted_i = float(row.get("deleted_offset") or 0.0)
        ends.append(deleted_i if deleted_i > created_i else duration)
    end_raw = max(ends)
    if end_raw <= created:
        end_raw = duration
    start = min(max(created - PAD_SECONDS, 0.0), duration)
    end = max(min(end_raw + PAD_SECONDS, duration), start)
    return start, end, first


async def _stored_checkpoint(pool: Any, recording_id: int, start: float) -> Any:
    """The nearest stored checkpoint at or before *start*, when the table carries one."""
    try:
        row = await _fetch_one(pool, _CHECKPOINT_SQL, (recording_id, start))
    except Exception:
        log.debug("Anticheat clip: checkpoint read for recording %s failed", recording_id,
                  exc_info=True)
        return None
    if not row:
        return None
    return checkpoint_seed({"payload": row.get("state"),
                            "source_size": row.get("source_size"),
                            "source_fingerprint": row.get("source_fingerprint")})


async def _head(holder: Any, path: str) -> tuple[bytes, Any]:
    piece, total, _identity = await holder.read_file_window(
        path, length=SEED_HEAD_BYTES, offset=0)
    head = bytes(piece) if isinstance(piece, (bytes, bytearray)) else b""
    return head, total


def _chunks(holder: Any, path: str, loop: Any) -> Any:
    """The node's file windows as the trim's chunk iterator (the transfer module's reader)."""
    return _NodeChunks(holder, path, loop, DOWNLOAD_CHUNK)


def _trim_to_file(holder: Any, path: str, start: float, end: float, seed: Any, target: str,
                  loop: Any) -> None:
    """Write the clip into *target*, resuming from *seed* when it can be followed."""
    if seed is not None:
        offered = False

        def emit(text: str) -> None:
            nonlocal offered
            offered = True
            out.write(text)

        with open(target, "w", encoding="utf-8", newline="") as out:
            try:
                trim_stream(_chunks(holder, path, loop), emit, start, end, seed=seed)
                return
            except Exception as exc:
                if offered:
                    raise
                log.warning("Anticheat clip: %s could not resume from its checkpoint (%s); "
                            "reading from its first frame.", os.path.basename(path), exc)
    with open(target, "w", encoding="utf-8", newline="") as out:
        trim_stream(_chunks(holder, path, loop), out.write, start, end)


async def _insert_clip(pool: Any, flag_id: int, session_id: int, ucid: str,
                       recording_id: int, path: str, start: float, end: float) -> int | None:
    """Insert the clip row; ``None`` when ``(flag_id, recording_id)`` already has one."""
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(_INSERT_SQL, (flag_id, session_id, ucid, recording_id, path,
                                            start, end))
            row = await cur.fetchone()
    return int(row["id"]) if row else None


async def _store_one(ctx: Any, pool: Any, server: Any, rows: list[dict], flag_id: int,
                     session_id: int, ucid: str, checkpoints_present: bool) -> dict | None:
    """Produce and store one recording's clip; ``None`` leaves no row."""
    start, end, rec = _window(rows)
    recording_id = int(rec["id"])
    full = file_path(rec.get("root"), rec.get("path"))
    if not full:
        log.warning("Anticheat clip: recording %s path cannot leave its root", recording_id)
        return None
    home = getattr(getattr(server, "instance", None), "home", None)
    if not home:
        log.warning("Anticheat clip: server %s has no instance home", getattr(server, "name", ""))
        return None
    holder = server.node
    seed = None
    if checkpoints_present:
        try:
            head, total = await _head(holder, full)
            stored = await _stored_checkpoint(pool, recording_id, start)
            if stored is not None:
                seed = _resume_from(head, total, stored)
        except Exception:
            log.debug("Anticheat clip: checkpoint seed for recording %s unavailable",
                      recording_id, exc_info=True)
    fd, tmp_path = tempfile.mkstemp(suffix=".acmi")
    os.close(fd)
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(ACMI_POOL, _trim_to_file, holder, full, start, end, seed,
                                   tmp_path, loop)
        target = os.path.join(home, *EVIDENCE_DIR, f"ac-{flag_id}-{recording_id}.acmi")
        create_directory = getattr(holder, "create_directory", None)
        if create_directory is not None:
            try:
                await create_directory(os.path.dirname(target))
            except Exception:
                log.exception("Anticheat clip: recording %s directory could not be created on %s",
                              recording_id, getattr(server, "name", ""))
                return None
        status = await holder.write_file(target, tmp_path, overwrite=True)
        if status != UploadStatus.OK:
            log.warning("Anticheat clip: recording %s was not stored on %s (%s)",
                        recording_id, getattr(server, "name", ""), status)
            return None
        clip_id = await _insert_clip(pool, flag_id, session_id, ucid, recording_id, target,
                                     start, end)
        if clip_id is None:
            log.debug("Anticheat clip: finding %s recording %s already has a row",
                      flag_id, recording_id)
            return None
        return {"id": clip_id, "path": target, "recording_id": recording_id,
                "start_s": start, "end_s": end}
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


async def collect(ctx: Any, flag_id: int, session_id: int, ucid: str) -> list[dict]:
    """Store the confirmed player's clips for one finding; never raises, returns rows written."""
    written: list[dict] = []
    try:
        pool = getattr(ctx, "read_pool", None)
        if pool is None:
            return written
        if not await _tacview_ready(pool):
            return written
        if await _fetch_one(pool, _CLIP_EXISTS_SQL, (flag_id,)) is not None:
            return written
        session = await _fetch_one(pool, _SESSION_SQL, (session_id,))
        if session is None:
            return written
        server_name = _text(session.get("server_name"))
        server = ctx.resolve_server(server_name)
        if server is None or getattr(server, "node", None) is None:
            log.debug("Anticheat clip: server %s has no node; finding %s keeps no clip",
                      server_name, flag_id)
            return written
        player = await _fetch_one(pool, _PLAYER_SQL, (ucid,))
        player_name = _text(player.get("name")) if player else ""
        ended = session.get("ended") or _utcnow()
        matches = await _fetch_all(
            pool, _MATCH_SQL,
            (server_name, ended, session.get("started"), ucid, player_name, player_name))
        if not matches:
            log.debug("Anticheat clip: no Tacview recording matches finding %s on %s",
                      flag_id, server_name)
            return written
        checkpoints = await _table_exists(pool, "tacview_checkpoints")
        for rows in _groups(matches):
            try:
                clip = await _store_one(ctx, pool, server, rows, flag_id, session_id, ucid,
                                        checkpoints)
            except Exception:
                log.exception("Anticheat clip: finding %s recording %s failed",
                              flag_id, rows[0].get("id"))
                continue
            if clip is not None:
                written.append(clip)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Anticheat clip collection failed for finding %s", flag_id)
    return written


def schedule(ctx: Any, flag_id: int, session_id: int, ucid: str) -> asyncio.Task | None:
    """Start the detached clip collection for *flag_id*; one task per finding at a time."""
    key = int(flag_id)
    current = _tasks.get(key)
    if current is not None and not current.done():
        return None
    task = asyncio.create_task(collect(ctx, key, session_id, ucid))
    _tasks[key] = task

    def _done(finished: asyncio.Task, at: int = key) -> None:
        if _tasks.get(at) is finished:
            _tasks.pop(at, None)

    task.add_done_callback(_done)
    return task


CLIP_REQUESTED = "Collecting the Tacview clip of finding {}."
CLIP_EXISTS = "Finding {} already has a Tacview clip."
CLIP_RUNNING = "The Tacview clip of finding {} is already being collected."
CLIP_UNAVAILABLE = "The Tacview clip of finding {} could not be started."


async def request_clip(ctx: Any, flag_id: int, session_id: int, ucid: str) -> ActionResult:
    """Schedule the finding's Tacview clip on demand and audit the request.

    A finding that already has a clip row is a no-op, and a collection task still running for
    the finding is reported as running rather than started twice; a stored clip is never
    changed or removed.
    """
    key = int(flag_id)
    pool = getattr(ctx, "read_pool", None)
    exists = False
    if pool is not None:
        try:
            exists = await _fetch_one(pool, _CLIP_EXISTS_SQL, (key,)) is not None
        except Exception:
            log.debug("Anticheat clip: existence check for finding %s failed", key, exc_info=True)
    if exists:
        return await audit_action(
            ctx,
            ActionResult(success=True, message=CLIP_EXISTS.format(key),
                         data={"flag_id": key, "scheduled": False, "exists": True}),
            message=f"clip already stored for finding #{key} ({ucid})")
    current = task_for(key)
    if current is not None and not current.done():
        return await audit_action(
            ctx,
            ActionResult(success=True, message=CLIP_RUNNING.format(key),
                         data={"flag_id": key, "scheduled": False, "exists": False,
                               "running": True}),
            message=f"clip already collecting for finding #{key} ({ucid})")
    try:
        task = schedule(ctx, key, int(session_id), ucid)
    except Exception:
        log.exception("Anticheat clip: scheduling finding %s failed", key)
        task = None
    if task is None:
        message = CLIP_UNAVAILABLE.format(key)
        return await audit_action(
            ctx, ActionResult(success=False, message=message), message=f"refused ({message})")
    return await audit_action(
        ctx,
        ActionResult(success=True, message=CLIP_REQUESTED.format(key),
                     data={"flag_id": key, "scheduled": True, "exists": False, "running": True}),
        message=f"collect clip for finding #{key} ({ucid})")


def task_for(flag_id: int) -> asyncio.Task | None:
    """The still-running collection task of *flag_id*, or ``None``."""
    return _tasks.get(int(flag_id))


async def drain() -> None:
    """Wait for every collection task started by this process."""
    while True:
        pending = [task for task in _tasks.values() if not task.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)
