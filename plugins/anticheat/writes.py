"""Database access for the anticheat plugin. Every write is append-only except a flag's status,
the confirmed-evidence archive move and the retention sweep of expired screenshots, clips and
closed sessions."""
from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)

EVIDENCE_FIELDS = ("detector", "severity", "detail", "measured", "expected")
#: directory, under the server's instance home, that holds the confirmed evidence
EVIDENCE_DIR = ("Screenshots", "evidences")
_MEDIA_TABLES = ("ac_screenshots", "ac_clips")


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def is_archived_evidence_path(path: Any) -> bool:
    """Whether *path* lies under ``Screenshots/evidences``, with either path separator."""
    parts = [part for part in _text(path).replace("\\", "/").split("/") if part]
    return any(parts[index].lower() == "screenshots"
               and parts[index + 1].lower() == "evidences"
               for index in range(len(parts) - 1))


def evidence_directory(home: str) -> str:
    """The confirmed-evidence directory under an instance *home*."""
    return os.path.join(home, *EVIDENCE_DIR)


def _file_name(path: Any) -> str:
    return _text(path).replace("\\", "/").rsplit("/", 1)[-1]


def _free_name(name: str, taken: set[str]) -> str:
    """*name* when free under *taken* (lowercased), else ``<stem>-<n><ext>`` for the first free n."""
    if name.lower() not in taken:
        return name
    stem, extension = os.path.splitext(name)
    index = 1
    while True:
        index += 1
        candidate = f"{stem}-{index}{extension}"
        if candidate.lower() not in taken:
            return candidate


async def archive_session_evidence(apool: Any, session_id: int, node: Any, home: str) -> dict:
    """Move a session's screenshot and clip files into ``Screenshots/evidences`` and update paths.

    Every ``ac_screenshots`` and ``ac_clips`` row of *session_id* whose path is not already under
    ``Screenshots/evidences`` is renamed through *node* into that directory, keeping its file name
    (``<stem>-<n><ext>`` on a name collision) and its stored path is updated. A file missing on the
    node is logged and its row keeps its path. A row already under ``Screenshots/evidences`` is
    skipped, so a second call moves nothing.

    Returns ``{"moved": n, "missing": n, "failed": n}``.
    """
    counts = {"moved": 0, "missing": 0, "failed": 0}
    if node is None or not home:
        return counts
    rename_file = getattr(node, "rename_file", None)
    if rename_file is None:
        counts["failed"] = 1
        return counts
    rows: list[dict] = []
    async with apool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cursor:
            for table in _MEDIA_TABLES:
                await cursor.execute(
                    f"SELECT id, path FROM {table} WHERE session_id = %s ORDER BY id",
                    (session_id,))
                for row in await cursor.fetchall() or ():
                    path = _text(row.get("path"))
                    if path and not is_archived_evidence_path(path):
                        rows.append({"table": table, "id": row.get("id"), "path": path})
    if not rows:
        return counts
    dest_dir = evidence_directory(home)
    taken: set[str] = set()
    list_files = getattr(node, "list_files", None)
    if list_files is not None:
        try:
            for entry in await list_files(dest_dir) or ():
                name = _file_name(entry[0])
                if name:
                    taken.add(name.lower())
        except Exception:  # noqa: BLE001 - a missing/listing-less destination is an empty one
            log.debug("Anticheat archive: listing %s failed", dest_dir, exc_info=True)
    create_directory = getattr(node, "create_directory", None)
    if create_directory is not None:
        try:
            await create_directory(dest_dir)
        except Exception:  # noqa: BLE001 - a failed directory create is reported per file below
            log.exception("Anticheat archive: creating %s failed", dest_dir)
    moved: list[dict] = []
    for row in rows:
        name = _file_name(row["path"])
        if not name:
            counts["failed"] += 1
            continue
        candidate = _free_name(name, taken)
        target = os.path.join(dest_dir, candidate)
        try:
            await rename_file(row["path"], target)
        except FileNotFoundError:
            counts["missing"] += 1
            log.warning("Anticheat archive: evidence file %s is missing on the node; row %s unchanged",
                        row["path"], row["id"])
            continue
        except Exception:  # noqa: BLE001 - an unreadable/unmovable file keeps its row unchanged
            counts["failed"] += 1
            log.exception("Anticheat archive: moving %s to %s failed", row["path"], target)
            continue
        taken.add(candidate.lower())
        moved.append({**row, "target": target})
    if moved:
        try:
            async with apool.connection() as conn:
                async with conn.cursor() as cursor:
                    for row in moved:
                        await cursor.execute(
                            f"UPDATE {row['table']} SET path = %s WHERE id = %s",
                            (row["target"], row["id"]))
        except Exception:  # noqa: BLE001 - the files are archived; a failed update keeps old paths
            log.exception("Anticheat archive: updating the stored evidence paths failed")
            counts["failed"] += len(moved)
            return counts
    counts["moved"] = len(moved)
    return counts


async def _ensure_player(cursor: Any, ucid: str, name: str | None = None) -> None:
    """Create a missing players row so the ac_sessions/ac_flags FK has a parent.

    Never overwrites an existing row: the mission plugin owns the player record and its prep
    insert updates name/last_seen. A blank name falls back to the ucid.
    """
    await cursor.execute("""
        INSERT INTO players (ucid, discord_id, name, last_seen)
        VALUES (%s, -1, %s, (now() AT TIME ZONE 'utc'))
        ON CONFLICT (ucid) DO NOTHING
    """, (ucid, name or ucid))


async def ensure_session(apool: Any, server_name: str, ucid: str, mission_name: str | None) -> int | None:
    async with apool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("""
                SELECT id FROM ac_sessions
                 WHERE ucid = %s
                   AND server_name = %s
                   AND mission_name IS NOT DISTINCT FROM %s
                   AND ended IS NULL
                 ORDER BY id DESC
                 LIMIT 1
            """, (ucid, server_name, mission_name))
            row = await cursor.fetchone()
            if row:
                return row[0]
            await _ensure_player(cursor, ucid)
            await cursor.execute("""
                INSERT INTO ac_sessions (ucid, server_name, mission_name)
                VALUES (%s, %s, %s)
                RETURNING id
            """, (ucid, server_name, mission_name))
            row = await cursor.fetchone()
            return row[0] if row else None


async def open_session(apool: Any, server_name: str, ucid: str, mission_name: str | None,
                       name: str | None = None) -> int | None:
    """Always open a fresh session row: one connection is one session."""
    async with apool.connection() as conn:
        async with conn.cursor() as cursor:
            await _ensure_player(cursor, ucid, name)
            await cursor.execute("""
                INSERT INTO ac_sessions (ucid, server_name, mission_name)
                VALUES (%s, %s, %s)
                RETURNING id
            """, (ucid, server_name, mission_name))
            row = await cursor.fetchone()
            return row[0] if row else None


async def close_session(apool: Any, session_id: int) -> None:
    async with apool.connection() as conn:
        await conn.execute("""
            UPDATE ac_sessions
               SET ended = (now() AT TIME ZONE 'utc')
             WHERE id = %s AND ended IS NULL
        """, (session_id,))


async def insert_screenshot(apool: Any, session_id: int, ucid: str, path: str,
                            mission_time: float | None, kind: str | None = None,
                            evidence_id: int | None = None) -> int | None:
    async with apool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("""
                INSERT INTO ac_screenshots (session_id, ucid, path, mission_time, kind, evidence_id)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
            """, (session_id, ucid, path, mission_time, kind, evidence_id))
            row = await cursor.fetchone()
            return row[0] if row else None


async def record_evidence(apool: Any, session_id: int, finding: Any, mission_time: float | None,
                          evidence_ref: str | None = None) -> int | None:
    async with apool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("""
                INSERT INTO ac_evidence (session_id, detector, severity, mission_time, measured, expected,
                                         detail, evidence_ref)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
            """, (session_id, finding.detector, finding.severity, mission_time,
                  Jsonb(finding.measured or {}), Jsonb(finding.expected or {}),
                  finding.detail, evidence_ref))
            row = await cursor.fetchone()
            return row[0] if row else None


async def open_flag(apool: Any, ucid: str, session_id: int, severity: str, score: float,
                    note: str) -> int | None:
    """One open flag per player and session; later findings raise its score instead of adding rows.

    The flag's severity is the highest evidence severity of the session: a critical finding raises
    an open statistical flag to critical, and an incoming statistical finding never lowers a
    critical flag. The score always adds and the note appends.

    Returns the flag row id (the existing row's id on update, the new id on insert), or ``None``
    when the statement yields no row.
    """
    async with apool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("""
                UPDATE ac_flags
                   SET score = score + %s,
                       severity = CASE WHEN severity = 'critical' OR %s = 'critical'
                                       THEN 'critical' ELSE severity END,
                       note = CASE WHEN note IS NULL OR note = '' THEN %s
                                   ELSE note || ' | ' || %s END
                 WHERE ucid = %s AND session_id = %s AND status = 'open'
                RETURNING id
            """, (score, severity, note, note, ucid, session_id))
            row = await cursor.fetchone()
            if row:
                return int(row[0])
            await _ensure_player(cursor, ucid)
            await cursor.execute("""
                INSERT INTO ac_flags (ucid, session_id, severity, score, note)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
            """, (ucid, session_id, severity, score, note))
            row = await cursor.fetchone()
            return int(row[0]) if row else None


async def update_samples(apool: Any, session_id: int, samples: int) -> None:
    if samples <= 0:
        return
    async with apool.connection() as conn:
        await conn.execute("UPDATE ac_sessions SET samples = %s WHERE id = %s", (samples, session_id))


async def close_sessions(apool: Any, server_name: str) -> None:
    async with apool.connection() as conn:
        await conn.execute("""
            UPDATE ac_sessions
               SET ended = (now() AT TIME ZONE 'utc')
             WHERE server_name = %s AND ended IS NULL
        """, (server_name,))


async def record_incident(apool: Any, server_name: str, finding: Any, mission_time: float | None,
                          payload: dict | None = None) -> int | None:
    """One immutable row for an incident that names no player.

    ``ac_sessions`` and ``ac_flags`` both require a ucid, so an unattributable incident gets its own
    server-scoped row: the evidence is what appeared, never who is suspected.
    """
    async with apool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("""
                INSERT INTO ac_incidents (server_name, detector, severity, mission_time, payload, detail)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
            """, (server_name, finding.detector, finding.severity, mission_time,
                  Jsonb(payload or {}), finding.detail))
            row = await cursor.fetchone()
            return row[0] if row else None


async def purge_retention(apool: Any, server_name: str, cutoff: datetime) -> dict:
    """Delete expired screenshots, clips and closed sessions for one server.

    A session carrying a flag in review status ``'confirm'`` (a confirmed finding) is protected:
    its screenshots and clips are never deleted and its session row is kept, however old. Only
    ``'confirm'`` is protected; ``'open'``, ``'watch'`` and ``'dismiss'`` flags follow
    ``retention_days`` like noise.

    A screenshot or clip row whose path lies under ``Screenshots/evidences`` is never deleted and
    its file is never reported for removal, whatever the row's session status; a closed session
    holding such a row is kept too.

    Returns ``{"screenshots": [paths], "clips": [paths], "sessions": count,
    "protected": {"screenshots": n, "clips": n, "sessions": n}}``. A closed session
    (``ended`` set) with no open or confirmed flag is deleted too, and any screenshot or clip
    files its cascade would remove are reported in the same path lists. The caller removes those
    files on the node; a path whose file is already gone is tolerated.
    """
    async with apool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("""
                SELECT COUNT(*) FROM ac_screenshots sc
                 USING ac_sessions s
                 WHERE sc.session_id = s.id
                   AND s.server_name = %s
                   AND sc.created < %s
                   AND EXISTS (SELECT 1 FROM ac_flags f
                                WHERE f.session_id = s.id AND f.status = 'confirm')
            """, (server_name, cutoff))
            row = await cursor.fetchone()
            protected_screenshots = int(row[0] or 0) if row else 0
            await cursor.execute("""
                SELECT COUNT(*) FROM ac_clips cl
                 USING ac_sessions s
                 WHERE cl.session_id = s.id
                   AND s.server_name = %s
                   AND cl.created < %s
                   AND EXISTS (SELECT 1 FROM ac_flags f
                                WHERE f.session_id = s.id AND f.status = 'confirm')
            """, (server_name, cutoff))
            row = await cursor.fetchone()
            protected_clips = int(row[0] or 0) if row else 0
            await cursor.execute("""
                SELECT COUNT(*) FROM ac_sessions s
                 WHERE s.server_name = %s
                   AND s.ended IS NOT NULL
                   AND s.ended < %s
                   AND EXISTS (SELECT 1 FROM ac_flags f
                                WHERE f.session_id = s.id AND f.status = 'confirm')
            """, (server_name, cutoff))
            row = await cursor.fetchone()
            protected_sessions = int(row[0] or 0) if row else 0
            screenshot_paths: list[str] = []
            await cursor.execute("""
                SELECT sc.id, sc.path FROM ac_screenshots sc
                 USING ac_sessions s
                 WHERE sc.session_id = s.id
                   AND s.server_name = %s
                   AND sc.created < %s
                   AND NOT EXISTS (SELECT 1 FROM ac_flags f
                                    WHERE f.session_id = s.id AND f.status = 'confirm')
                ORDER BY sc.id
            """, (server_name, cutoff))
            screenshot_ids = [row[0] for row in await cursor.fetchall()
                              if row and not is_archived_evidence_path(row[1])]
            if screenshot_ids:
                await cursor.execute(
                    "DELETE FROM ac_screenshots WHERE id = ANY(%s) RETURNING path",
                    (screenshot_ids,))
                screenshot_paths = [row[0] for row in await cursor.fetchall()
                                    if row and row[0]]
            clip_paths: list[str] = []
            await cursor.execute("""
                SELECT cl.id, cl.path FROM ac_clips cl
                 USING ac_sessions s
                 WHERE cl.session_id = s.id
                   AND s.server_name = %s
                   AND cl.created < %s
                   AND NOT EXISTS (SELECT 1 FROM ac_flags f
                                    WHERE f.session_id = s.id AND f.status = 'confirm')
                ORDER BY cl.id
            """, (server_name, cutoff))
            clip_ids = [row[0] for row in await cursor.fetchall()
                        if row and not is_archived_evidence_path(row[1])]
            if clip_ids:
                await cursor.execute(
                    "DELETE FROM ac_clips WHERE id = ANY(%s) RETURNING path", (clip_ids,))
                clip_paths = [row[0] for row in await cursor.fetchall() if row and row[0]]
            await cursor.execute("""
                SELECT s.id FROM ac_sessions s
                 WHERE s.server_name = %s
                   AND s.ended IS NOT NULL
                   AND s.ended < %s
                   AND NOT EXISTS (SELECT 1 FROM ac_flags f
                                    WHERE f.session_id = s.id
                                      AND f.status IN ('open', 'confirm'))
            """, (server_name, cutoff))
            candidate_sessions = [row[0] for row in await cursor.fetchall() if row]
            if candidate_sessions:
                await cursor.execute("""
                    SELECT sc.session_id AS id, sc.path AS path FROM ac_screenshots sc
                     WHERE sc.session_id = ANY(%s)
                    UNION ALL
                    SELECT cl.session_id AS id, cl.path AS path FROM ac_clips cl
                     WHERE cl.session_id = ANY(%s)
                """, (candidate_sessions, candidate_sessions))
                archived_sessions = {row[0] for row in await cursor.fetchall()
                                     if row and is_archived_evidence_path(row[1])}
                session_ids = [session_id for session_id in candidate_sessions
                               if session_id not in archived_sessions]
            else:
                session_ids = []
            if session_ids:
                await cursor.execute("""
                    SELECT sc.path FROM ac_screenshots sc
                     WHERE sc.session_id = ANY(%s)
                """, (session_ids,))
                screenshot_paths.extend(row[0] for row in await cursor.fetchall()
                                        if row and row[0]
                                        and not is_archived_evidence_path(row[0]))
                await cursor.execute("""
                    SELECT cl.path FROM ac_clips cl
                     WHERE cl.session_id = ANY(%s)
                """, (session_ids,))
                clip_paths.extend(row[0] for row in await cursor.fetchall()
                                  if row and row[0]
                                  and not is_archived_evidence_path(row[0]))
                await cursor.execute("DELETE FROM ac_sessions WHERE id = ANY(%s)", (session_ids,))
    return {"screenshots": screenshot_paths, "clips": clip_paths,
            "sessions": len(session_ids),
            "protected": {"screenshots": protected_screenshots, "clips": protected_clips,
                          "sessions": protected_sessions}}


async def list_open_flags(apool: Any, server_name: str, limit: int = 20) -> list[dict]:
    async with apool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("""
                SELECT f.id, f.ucid, p.name, f.severity, f.score, f.opened, f.note, s.mission_name
                  FROM ac_flags f
                  JOIN ac_sessions s ON s.id = f.session_id
                  LEFT JOIN players p ON p.ucid = f.ucid
                 WHERE f.status = 'open' AND s.server_name = %s
                 ORDER BY f.score DESC, f.opened DESC
                 LIMIT %s
            """, (server_name, limit))
            rows = await cursor.fetchall()
            return [
                {"id": row[0], "ucid": row[1], "name": row[2], "severity": row[3], "score": row[4],
                 "opened": row[5], "note": row[6], "mission": row[7]}
                for row in rows
            ]
