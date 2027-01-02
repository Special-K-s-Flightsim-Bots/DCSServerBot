"""Database access for the anticheat plugin. Every write is append-only except a flag's status."""
from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

EVIDENCE_FIELDS = ("detector", "severity", "detail", "measured", "expected")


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
