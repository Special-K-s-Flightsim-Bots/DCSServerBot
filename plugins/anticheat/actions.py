"""The anticheat review actions: the data layer behind the console's review page.

Six reads (``anticheat_queue``, ``anticheat_finding``, ``anticheat_incidents``,
``anticheat_incident``, ``anticheat_servers``, ``anticheat_screenshot``) return plain dict/list
data under
``ActionResult.data``, and one write (``anticheat_decide``) records a person's decision on a flag.

``anticheat_decide`` sets the flag's status, decision, reviewer, closed time and review note.
A ``watch`` decision also adds the player to the bot's watchlist through the mission plugin's
``watch_player`` action; a ``confirm`` decision moves the session's screenshot and clip files
into ``Screenshots/evidences`` and updates their stored paths. Nothing here bans, kicks or
messages a player, and evidence rows are never changed.
"""
from __future__ import annotations

import logging
import mimetypes
import os
from dataclasses import dataclass
from typing import Any

from core.action_results import NOT_FOUND, ActionResult
from core.actions import action, audit_action, call_action
from psycopg.rows import dict_row

from plugins.anticheat import clips, writes

log = logging.getLogger(__name__)

DECISIONS = ("dismiss", "watch", "confirm")
STALE_REFUSAL = "not_open"
SEVERITIES = ("critical", "statistical")
STATUSES = ("open", "dismiss", "watch", "confirm")
ORDERS = ("score", "player", "severity", "server", "mission", "opened", "screenshots",
          "detectors")
ORDER_ALIASES = {"newest": "opened"}
DIRECTIONS = ("asc", "desc")
DEFAULT_STATUS = "open"
LIKE_ESCAPE = "!"
WATCH_ACTION = "watch_player"

DB_UNAVAILABLE = "The database is not available."
DECIDED_MESSAGES = {
    "dismiss": "Finding {} was dismissed.",
    "watch": "Finding {} is on watch; the player was added to the watchlist.",
    "confirm": "Finding {} was confirmed.",
}

_QUEUE_ORDER_COLUMNS = {
    "score": "f.score",
    "player": "p.name",
    "severity": "f.severity",
    "server": "s.server_name",
    "mission": "s.mission_name",
    "opened": "f.opened",
    "screenshots": "screenshots",
    "detectors": "detectors",
}
_QUEUE_DEFAULT_DIRECTION = {
    "score": "desc",
    "player": "asc",
    "severity": "asc",
    "server": "asc",
    "mission": "asc",
    "opened": "desc",
    "screenshots": "desc",
    "detectors": "asc",
}


@dataclass
class AnticheatScreenshotResult(ActionResult):
    """Result of a screenshot read: the image bytes and their content type.

    ``content`` and ``content_type`` are fields rather than part of ``data`` so ``to_dict`` stays
    JSON-serialisable. A missing row or an unreadable file answers ``success=False`` with
    ``code=NOT_FOUND`` and empty bytes.
    """
    content: bytes = b""
    content_type: str = ""
    screenshot_id: int = 0
    server_name: str = ""


def _pool(ctx: Any) -> Any:
    """The pool this caller's database work runs on, or ``None``."""
    return getattr(ctx, "read_pool", None)


def _text(value: Any) -> str:
    """*value* as a string; ``None`` and unreadable values are ``''``."""
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _like(value: str) -> str:
    """*value* as a ``LIKE`` pattern with ``%`` and ``_`` literal."""
    return (value.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
            .replace("%", LIKE_ESCAPE + "%")
            .replace("_", LIKE_ESCAPE + "_"))


def _ident(value: Any) -> int | None:
    """*value* as a whole row id, or ``None`` when it is not one."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _scoped(ctx: Any):
    """``visible(server_name) -> bool`` applying the caller's per-server scope, ONE rule for every read.

    A caller with no scope (root/admin and every non-web transport) sees every server. A restricted
    scope keeps only servers :func:`services.webservice.scope.server_in_scope` allows, resolved
    through the context's own server registry; a server that does not resolve is not visible. The
    answer is memoised per call so a list read resolves each server name once.
    """
    scope = getattr(ctx, "_scope", None)
    if scope is None or bool(getattr(scope, "unrestricted", False)):
        return lambda server_name: True
    from services.webservice.scope import server_in_scope

    cache: dict[str, bool] = {}

    def visible(server_name: Any) -> bool:
        name = _text(server_name).strip()
        if name not in cache:
            resolver = getattr(ctx, "resolve_server", None)
            server = resolver(name) if name and callable(resolver) else None
            cache[name] = server is not None and server_in_scope(scope, server)
        return cache[name]

    return visible


def _flag_row(row: Any) -> dict:
    """One queue row as plain data: detectors as a list, screenshots as an int."""
    data = dict(row)
    data["detectors"] = [str(name) for name in (data.get("detectors") or ())]
    data["screenshots"] = int(data.get("screenshots") or 0)
    return data


def _clip_title(clip: dict) -> str:
    """A readable label for one stored clip: its file stem, else the recording it came from."""
    base = os.path.basename(_text(clip.get("path")).replace("\\", "/"))
    stem = base[:-5] if base.lower().endswith(".acmi") else os.path.splitext(base)[0]
    if stem:
        return stem
    recording_id = clip.get("recording_id")
    return f"recording {recording_id}" if recording_id is not None else "Tacview clip"


@action(kind="read")
async def anticheat_queue(ctx: Any, server: str = "", severity: str = "", status: str = "open",
                          q: str = "", order: str = "severity",
                          direction: str = "") -> ActionResult:
    """Flagged sessions for the review queue, one row per flag, grouped per player by the page.

    Filters: ``server`` (exact server name), ``severity`` (critical/statistical), ``status``
    (open/dismiss/watch/confirm, empty or ``any`` for every status, default ``open``) and ``q``
    (case-insensitive substring of the player's display name or the UCID). ``order`` is one of
    ``severity`` (default: critical before statistical, newest opened first within a severity),
    ``score``, ``player``, ``server``, ``mission``, ``opened``, ``screenshots`` or ``detectors``;
    ``newest`` stays an alias of ``opened``. ``direction`` is ``asc`` or ``desc``; empty takes
    the column's default (``desc`` for score, opened and screenshots, ``asc`` for the rest).
    Every ordering ends with the flag id as a stable tiebreaker. Unknown values are refused.

    Each row carries the flag id, ucid, player_name, server_name, mission_name, severity, score,
    status, opened, the distinct evidence detector names of the session (``detectors``) and the
    number of stored screenshots of the session (``screenshots``).
    """
    server_name = _text(server).strip()
    sev = _text(severity).strip().lower()
    state_filter = _text(status).strip().lower()
    search = _text(q).strip()
    raw_order = _text(order).strip().lower() or "severity"
    if raw_order in ORDER_ALIASES:
        order_by = ORDER_ALIASES[raw_order]
    elif raw_order in ORDERS:
        order_by = raw_order
    else:
        return ActionResult(success=False, message=f"Unknown order '{raw_order}'.")
    direction_by = _text(direction).strip().lower()
    if direction_by and direction_by not in DIRECTIONS:
        return ActionResult(success=False, message=f"Unknown direction '{direction_by}'.")
    if not direction_by:
        direction_by = _QUEUE_DEFAULT_DIRECTION[order_by]
    if sev and sev not in SEVERITIES:
        return ActionResult(success=False, message=f"Unknown severity '{sev}'.")
    if state_filter in ("", "any"):
        state_filter = ""
    elif state_filter not in STATUSES:
        return ActionResult(success=False, message=f"Unknown status '{state_filter}'.")
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    where: list[str] = []
    params: list[Any] = []
    if server_name:
        where.append("s.server_name = %s")
        params.append(server_name)
    if sev:
        where.append("f.severity = %s")
        params.append(sev)
    if state_filter:
        where.append("f.status = %s")
        params.append(state_filter)
    if search:
        pattern = f"%{_like(search)}%"
        where.append(f"(p.name ILIKE %s ESCAPE '{LIKE_ESCAPE}'"
                     f" OR f.ucid ILIKE %s ESCAPE '{LIKE_ESCAPE}')")
        params.extend([pattern, pattern])
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    if order_by == "severity":
        order_clause = (f"f.severity {direction_by.upper()}, f.opened DESC, "
                        f"f.id DESC")
    else:
        order_clause = (f"{_QUEUE_ORDER_COLUMNS[order_by]} {direction_by.upper()}, "
                        f"f.id {direction_by.upper()}")
    statement = f"""
        SELECT f.id, f.ucid, p.name AS player_name, s.server_name, s.mission_name,
               CASE WHEN f.severity = 'critical' OR EXISTS (
                        SELECT 1 FROM ac_evidence e
                         WHERE e.session_id = f.session_id AND e.severity = 'critical')
                    THEN 'critical' ELSE f.severity END AS severity,
               f.score, f.status, f.opened,
               COALESCE((SELECT ARRAY_AGG(DISTINCT e.detector ORDER BY e.detector)
                           FROM ac_evidence e WHERE e.session_id = f.session_id),
                        ARRAY[]::text[]) AS detectors,
               (SELECT COUNT(*) FROM ac_screenshots sc
                 WHERE sc.session_id = f.session_id) AS screenshots
          FROM ac_flags f
          JOIN ac_sessions s ON s.id = f.session_id
          LEFT JOIN players p ON p.ucid = f.ucid
          {clause}
         ORDER BY {order_clause}
    """
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(statement, tuple(params))
                rows = await cur.fetchall()
    except Exception:
        log.exception("anticheat_queue failed")
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    visible = _scoped(ctx)
    return ActionResult(success=True, message="", data={
        "flags": [_flag_row(row) for row in rows or ()
                  if visible(row.get("server_name"))],
        "server": server_name or None,
        "severity": sev or None,
        "status": state_filter or None,
        "query": search or None,
        "order": order_by,
        "direction": direction_by,
    })


@action(kind="read")
async def anticheat_finding(ctx: Any, flag_id: int) -> ActionResult:
    """One flag with its session, its player, the session's evidence (newest first) and screenshots.

    ``data`` holds ``flag``, ``session`` and ``player`` (the players row, or ``None`` when the
    player is not in the roster), ``evidence`` (id, detector, severity, mission_time, created,
    measured, expected, detail, evidence_ref, newest first), ``screenshots`` (id, path,
    mission_time, created, oldest first) and ``clips`` (id, path, recording_id, start_s, end_s,
    created, title, oldest first).
    """
    key = _ident(flag_id)
    if key is None:
        return ActionResult(success=False, message="A finding id is required.", code=NOT_FOUND)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("""
                    SELECT id, ucid, session_id, severity, score, status, opened, closed,
                           reviewer, decision, note, review_note
                      FROM ac_flags WHERE id = %s
                """, (key,))
                flag = await cur.fetchone()
                if flag is None:
                    return ActionResult(success=False, message=f"No finding with id {key}.",
                                        code=NOT_FOUND)
                session_id = flag["session_id"]
                await cur.execute("""
                    SELECT id, ucid, server_name, mission_name, started, ended, samples,
                           agent_state, agent_version
                      FROM ac_sessions WHERE id = %s
                """, (session_id,))
                session = await cur.fetchone()
                if session is not None and not _scoped(ctx)(session.get("server_name")):
                    return ActionResult(success=False, message=f"No finding with id {key}.",
                                        code=NOT_FOUND)
                await cur.execute("SELECT ucid, name FROM players WHERE ucid = %s",
                                  (flag["ucid"],))
                player = await cur.fetchone()
                await cur.execute("""
                    SELECT id, detector, severity, mission_time, created, measured, expected,
                           detail, evidence_ref
                      FROM ac_evidence WHERE session_id = %s
                     ORDER BY created DESC, id DESC
                """, (session_id,))
                evidence = await cur.fetchall()
                await cur.execute("""
                    SELECT id, path, mission_time, created, kind, evidence_id
                      FROM ac_screenshots WHERE session_id = %s
                     ORDER BY mission_time ASC NULLS LAST, id ASC
                """, (session_id,))
                screenshots = await cur.fetchall()
                await cur.execute("""
                    SELECT id, path, recording_id, start_s, end_s, created
                      FROM ac_clips WHERE flag_id = %s
                     ORDER BY id ASC
                """, (key,))
                clip_rows = await cur.fetchall()
    except Exception:
        log.exception("anticheat_finding failed")
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    clips_data: list[dict] = []
    for row in clip_rows or ():
        item = dict(row)
        item["title"] = _clip_title(item)
        clips_data.append(item)
    evidence_data = [dict(row) for row in evidence or ()]
    flag_data = dict(flag)
    if any(_text(row.get("severity")).strip().lower() == "critical" for row in evidence_data):
        flag_data["severity"] = "critical"
    return ActionResult(success=True, message="", data={
        "flag": flag_data,
        "session": dict(session) if session is not None else None,
        "player": dict(player) if player is not None else None,
        "evidence": evidence_data,
        "screenshots": [dict(row) for row in screenshots or ()],
        "clips": clips_data,
    })


@action(kind="read")
async def anticheat_incidents(ctx: Any, server: str = "") -> ActionResult:
    """Server-scoped incidents, newest first, optionally filtered by server.

    Each row carries id, server_name, mission_name, detector, severity, mission_time, created,
    status, detail, the stored ``payload`` and its ``candidates`` list (empty when none).
    """
    server_name = _text(server).strip()
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    clause = "WHERE server_name = %s" if server_name else ""
    params = (server_name,) if server_name else ()
    statement = f"""
        SELECT id, server_name, mission_name, detector, severity, mission_time, created,
               status, detail, payload
          FROM ac_incidents {clause}
         ORDER BY created DESC, id DESC
    """
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(statement, params)
                rows = await cur.fetchall()
    except Exception:
        log.exception("anticheat_incidents failed")
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    visible = _scoped(ctx)
    incidents: list[dict] = []
    for row in rows or ():
        if not visible(row.get("server_name")):
            continue
        data = dict(row)
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
        data["payload"] = payload
        candidates = payload.get("candidates")
        data["candidates"] = [dict(item) for item in candidates if isinstance(item, dict)] \
            if isinstance(candidates, list) else []
        incidents.append(data)
    return ActionResult(success=True, message="", data={"incidents": incidents,
                                                         "server": server_name or None})


@action(kind="read")
async def anticheat_incident(ctx: Any, id: int) -> ActionResult:
    """One incident with its stored payload decoded.

    ``data`` holds ``incident``: id, server_name, mission_name, detector, severity, mission_time,
    created, status, detail and ``payload`` (the stored JSON object, empty when the row carries
    none) plus ``candidates`` (the payload's list of connected accounts, empty when none). A
    missing or non-numeric id answers ``success=False`` with ``code=NOT_FOUND``.
    """
    key = _ident(id)
    if key is None:
        return ActionResult(success=False, message="An incident id is required.", code=NOT_FOUND)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("""
                    SELECT id, server_name, mission_name, detector, severity, mission_time,
                           created, status, detail, payload
                      FROM ac_incidents WHERE id = %s
                """, (key,))
                row = await cur.fetchone()
    except Exception:
        log.exception("anticheat_incident failed")
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    if row is None or not _scoped(ctx)(row.get("server_name")):
        return ActionResult(success=False, message=f"No incident with id {key}.",
                            code=NOT_FOUND)
    data = dict(row)
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
    data["payload"] = payload
    candidates = payload.get("candidates")
    data["candidates"] = [dict(item) for item in candidates if isinstance(item, dict)] \
        if isinstance(candidates, list) else []
    return ActionResult(success=True, message="", data={"incident": data})


@action(kind="read")
async def anticheat_servers(ctx: Any) -> ActionResult:
    """The server names that hold anticheat sessions or incidents, sorted."""
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("""
                    SELECT server_name FROM ac_sessions
                    UNION
                    SELECT server_name FROM ac_incidents
                    ORDER BY server_name
                """)
                rows = await cur.fetchall()
    except Exception:
        log.exception("anticheat_servers failed")
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    visible = _scoped(ctx)
    servers = [str(row["server_name"]) for row in rows or ()
               if row.get("server_name") and visible(row.get("server_name"))]
    return ActionResult(success=True, message="", data={"servers": servers})


@action(kind="read")
async def anticheat_screenshot(ctx: Any, screenshot_id: int) -> AnticheatScreenshotResult:
    """The image bytes of one stored takeoff screenshot.

    The file path is read from the ``ac_screenshots`` row and is the only path the node is asked
    for; the server is resolved from the row's session. A missing row, an unknown server or an
    unreadable file answers ``success=False`` with ``code=NOT_FOUND`` and empty ``content``.
    """
    key = _ident(screenshot_id)
    if key is None:
        return AnticheatScreenshotResult(success=False, message="A screenshot id is required.",
                                         code=NOT_FOUND)
    pool = _pool(ctx)
    if pool is None:
        return AnticheatScreenshotResult(success=False, message=DB_UNAVAILABLE,
                                         screenshot_id=key)
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("""
                    SELECT sc.id, sc.path, sc.session_id, s.server_name
                      FROM ac_screenshots sc
                      JOIN ac_sessions s ON s.id = sc.session_id
                     WHERE sc.id = %s
                """, (key,))
                row = await cur.fetchone()
    except Exception:
        log.exception("anticheat_screenshot failed")
        return AnticheatScreenshotResult(success=False, message=DB_UNAVAILABLE,
                                         screenshot_id=key)
    if row is None or not _scoped(ctx)(row.get("server_name")):
        return AnticheatScreenshotResult(success=False, message=f"No screenshot with id {key}.",
                                         code=NOT_FOUND, screenshot_id=key)
    path = _text(row.get("path")).strip()
    server_name = _text(row.get("server_name"))
    if not path:
        return AnticheatScreenshotResult(success=False,
                                         message=f"Screenshot {key} stores no path.",
                                         code=NOT_FOUND, screenshot_id=key,
                                         server_name=server_name)
    server = ctx.resolve_server(server_name)
    if server is None or getattr(server, "node", None) is None:
        return AnticheatScreenshotResult(success=False,
                                         message=f"Server '{server_name}' not found.",
                                         code=NOT_FOUND, screenshot_id=key,
                                         server_name=server_name)
    try:
        content = await server.node.read_file(path)
    except Exception:
        log.exception("anticheat_screenshot: reading the file from %s failed", server_name)
        content = None
    if not isinstance(content, bytes) or not content:
        return AnticheatScreenshotResult(
            success=False,
            message=f"The screenshot file of id {key} is not available on {server_name}.",
            code=NOT_FOUND, screenshot_id=key, server_name=server_name)
    guessed = mimetypes.guess_type(path)[0] or ""
    content_type = guessed if guessed.startswith("image/") else "application/octet-stream"
    return AnticheatScreenshotResult(
        success=True, message="", content=content, content_type=content_type,
        screenshot_id=key, server_name=server_name,
        data={"screenshot_id": key, "server_name": server_name, "path": path})


async def _archive_evidence(ctx: Any, pool: Any, flag: dict) -> None:
    """Move the confirmed session's evidence files into Screenshots/evidences; never raises."""
    server_name = _text(flag.get("server_name"))
    resolver = getattr(ctx, "resolve_server", None)
    server = resolver(server_name) if server_name and callable(resolver) else None
    node = getattr(server, "node", None) if server is not None else None
    home = getattr(getattr(server, "instance", None), "home", None)
    if node is None or not home:
        log.debug("Anticheat: no server node for '%s'; evidence of session %s not archived",
                  server_name, flag.get("session_id"))
        return
    try:
        counts = await writes.archive_session_evidence(
            pool, int(flag.get("session_id")), node, home)
    except Exception:  # noqa: BLE001 - a failed archive never undoes the decision
        log.exception("Anticheat: archiving the evidence of session %s failed",
                      flag.get("session_id"))
        return
    if counts.get("moved"):
        log.info("Anticheat: moved %d evidence files of session %s to Screenshots/evidences",
                 counts["moved"], flag.get("session_id"))
    if counts.get("missing") or counts.get("failed"):
        log.warning("Anticheat: evidence archive of session %s left %d missing and %d failed rows",
                    flag.get("session_id"), counts.get("missing", 0), counts.get("failed", 0))


@action
async def anticheat_decide(ctx: Any, flag_id: int, decision: str, note: str = "",
                           actor: str = "") -> ActionResult:
    """Record the reviewer's decision on one open flag.

    ``decision`` is ``dismiss``, ``watch`` or ``confirm``. The flag is updated to
    ``status = decision``, ``decision = decision``, ``reviewer``, ``closed = utc now`` and
    ``review_note = note``. A ``watch`` decision also adds the player to the watchlist through the
    mission plugin's ``watch_player`` action, with the note (or the finding's own detail when no
    note was given) as the reason; a player already on the watchlist is left as it is. A
    ``confirm`` decision moves the session's screenshot and clip files into
    ``<instance home>/Screenshots/evidences`` and updates their stored paths; a missing file or a
    failed move is logged and leaves that row's path unchanged.

    Refused without writing: an unknown decision, a missing flag, a flag that is not open, and a
    ``watch`` that has neither a note nor a finding detail for the watchlist reason. ``actor`` is
    the reviewer name; when empty it is read from the context's audit identity.
    """
    key = _ident(flag_id)
    wanted = _text(decision).strip().lower()
    if wanted not in DECISIONS:
        message = f"Unknown decision '{_text(decision).strip()}'. Use dismiss, watch or confirm."
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message})")
    if key is None:
        message = "A finding id is required."
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message})")
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    review_note = _text(note).strip()
    reviewer = (_text(actor).strip()
                or _text(getattr(ctx, "_audit_user", "")).strip()
                or _text(getattr(ctx, "audit_actor", "")).strip())
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("""
                    SELECT f.id, f.ucid, f.session_id, f.status, f.note, s.server_name
                      FROM ac_flags f
                      JOIN ac_sessions s ON s.id = f.session_id
                     WHERE f.id = %s
                """, (key,))
                flag = await cur.fetchone()
    except Exception as ex:
        log.exception("anticheat_decide failed")
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=f"failed ({ex})")
    if flag is None or not _scoped(ctx)(flag.get("server_name")):
        message = f"No finding with id {key}."
        return await audit_action(ctx, ActionResult(success=False, message=message,
                                                    code=NOT_FOUND),
                                  message=f"refused ({message})")
    status = _text(flag.get("status"))
    if status != "open":
        message = f"Finding {key} is already {status}."
        return await audit_action(ctx, ActionResult(success=False, message=message,
                                                    data={"reason": STALE_REFUSAL,
                                                          "status": status}),
                                  message=f"refused ({message})")
    ucid = _text(flag.get("ucid"))
    watch_reason = ""
    if wanted == "watch":
        watch_reason = review_note or _text(flag.get("note")).strip()
        if not watch_reason:
            message = "Watch needs a reason: the finding or a note."
            return await audit_action(ctx, ActionResult(success=False, message=message),
                                      message=f"refused ({message})")
    watchlist_added = False
    if wanted == "watch":
        try:
            async with pool.connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT 1 AS present FROM watchlist WHERE player_ucid = %s", (ucid,))
                    present = await cur.fetchone() is not None
        except Exception as ex:
            log.exception("anticheat_decide failed")
            return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                      message=f"failed ({ex})")
        if not present:
            from plugins.mission.actions import MAX_WATCH_REASON_LENGTH
            added = await call_action(
                WATCH_ACTION, ctx, ucid=ucid,
                reason=watch_reason[:MAX_WATCH_REASON_LENGTH].rstrip(),
                sender=reviewer)
            if not added.success:
                message = added.message or "The player could not be added to the watchlist."
                return await audit_action(ctx, ActionResult(success=False, message=message),
                                          message=f"refused ({message})")
            watchlist_added = True
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("""
                    UPDATE ac_flags
                       SET status = %s, decision = %s, reviewer = %s,
                           closed = (now() AT TIME ZONE 'utc'), review_note = %s
                     WHERE id = %s AND status = 'open'
                    RETURNING id
                """, (wanted, wanted, reviewer, review_note or None, key))
                updated = await cur.fetchone()
    except Exception as ex:
        log.exception("anticheat_decide failed")
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=f"failed ({ex})")
    if updated is None:
        message = f"Finding {key} is already decided."
        return await audit_action(ctx, ActionResult(success=False, message=message,
                                                    data={"reason": STALE_REFUSAL}),
                                  message=f"refused ({message})")
    if wanted == "confirm":
        await _archive_evidence(ctx, pool, flag)
        try:
            clips.schedule(ctx, key, int(flag["session_id"]), ucid)
        except Exception:
            log.exception("anticheat_decide: scheduling the clip of finding %s failed", key)
    return await audit_action(
        ctx,
        ActionResult(success=True, message=DECIDED_MESSAGES[wanted].format(key),
                      data={"flag_id": key, "decision": wanted, "status": wanted,
                            "reviewer": reviewer, "watchlist_added": watchlist_added}),
        message=f"{wanted} finding #{key} ({ucid}) review_note={review_note or '-'}")


async def anticheat_flag_status(pool: Any, flag_id: Any) -> str | None:
    """Current status of one finding, or ``None`` when no finding has that id.

    Not an action: this is the state read a button press makes before opening a control.
    Database errors propagate to the caller.
    """
    key = _ident(flag_id)
    if key is None or pool is None:
        return None
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT status FROM ac_flags WHERE id = %s", (key,))
            row = await cur.fetchone()
    return _text(row.get("status")) if row else None
