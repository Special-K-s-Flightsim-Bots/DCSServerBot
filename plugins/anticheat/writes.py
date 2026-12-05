"""Database access for the anticheat plugin. Every write is append-only except a flag's status."""
from __future__ import annotations

from typing import Any

EVIDENCE_FIELDS = ("detector", "severity", "detail", "measured", "expected")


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
            await cursor.execute("""
                INSERT INTO ac_sessions (ucid, server_name, mission_name)
                VALUES (%s, %s, %s)
                RETURNING id
            """, (ucid, server_name, mission_name))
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
            """, (session_id, finding.detector, finding.severity, mission_time, finding.measured,
                  finding.expected, finding.detail, evidence_ref))
            row = await cursor.fetchone()
            return row[0] if row else None


async def open_flag(apool: Any, ucid: str, session_id: int, severity: str, score: float,
                    note: str) -> None:
    """One open flag per player and session; later findings raise its score instead of adding rows."""
    async with apool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("""
                UPDATE ac_flags
                   SET score = score + %s,
                       note = CASE WHEN note IS NULL OR note = '' THEN %s
                                   ELSE note || ' | ' || %s END
                 WHERE ucid = %s AND session_id = %s AND status = 'open'
            """, (score, note, note, ucid, session_id))
            if cursor.rowcount:
                return
            await cursor.execute("""
                INSERT INTO ac_flags (ucid, session_id, severity, score, note)
                VALUES (%s, %s, %s, %s, %s)
            """, (ucid, session_id, severity, score, note))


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
