"""Every INSERT and UPDATE of the ticket desk — one transaction per operation.

A caller opens the connection (``async with pool.connection() as conn``) and these functions run all
of their statements on ONE cursor of it, so an operation is atomic without any function here owning
transaction boundaries. ``updated_at`` is written HERE rather than by a trigger, so the whole write
path reads in one file (a trigger would also fire for a migration's own DDL sweep).

The transcript is a ``jsonb`` column and is therefore bound as :class:`psycopg.types.json.Jsonb`: a
bare ``dict`` raises ``cannot adapt type 'dict'`` inside the driver, and in a listener's per-handler
``except`` that becomes a log line while the write silently never happens.

Two rules live in :func:`add_message` because both are facts about a MESSAGE and not about a door:
the accept (the first message a staff member writes takes the ticket out of ``open``) and the fact
that a message's own files are inserted by the caller after the message exists.
"""
from __future__ import annotations

from typing import Any, Iterable

from psycopg.types.json import Jsonb

from . import transcript
from .const import AUTHOR_STAFF, STATUS_ACCEPTED, STATUS_CLOSED, STATUS_OPEN

#: ``(now() AT TIME ZONE 'utc')`` — the project's UTC timestamp expression, spelled once per write.
NOW_UTC = "(now() AT TIME ZONE 'utc')"


async def create_ticket(cur: Any, *, ticket_type: str, subject: str, body: str,
                        reporter_key: str, reporter_name: str, source: str,
                        scope_token: str | None = None,
                        site_key: str | None = None, server_name: str | None = None,
                        reporter_discord_id: int | None = None,
                        reporter_ucid: str | None = None) -> tuple[int, int]:
    """Insert ONE ticket with its opening message, and answer ``(ticket_id, message_id)``.

    The opening message is part of the same insert sequence, so a ticket can never exist with an
    empty thread; both statements run on the caller's transaction. ``source`` is the DOOR the ticket
    came through (``web`` / ``console`` / ``discord``), passed by the caller rather than assumed: a
    statement here cannot tell the surfaces apart.

    ``server_name`` is the server the ticket is ABOUT (``NULL`` when none was named), stored so the
    admin ping can resolve that server's own admin channel.

    The message's id is answered because a ticket's FIRST message is where its opening files hang:
    without it a caller would have to look the message up again to attach them.
    """
    await cur.execute(
        "INSERT INTO tk_tickets (ticket_type, scope_token, site_key, server_name, subject, "
        "reporter_key, reporter_discord_id, reporter_name, reporter_ucid) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (ticket_type, scope_token, site_key, server_name, subject, reporter_key,
         reporter_discord_id, reporter_name, reporter_ucid))
    row = await cur.fetchone()
    ticket_id = int(row["id"] if isinstance(row, dict) else row[0])
    message_id = await add_message(cur, ticket_id, author_key=reporter_key,
                                   author_name=reporter_name, author_kind="reporter", body=body,
                                   source=source)
    return ticket_id, int(message_id or 0)


async def add_message(cur: Any, ticket_id: int, *, author_key: str, author_name: str,
                      author_kind: str, body: str, source: str, hidden: bool = False,
                      discord_message_id: int | None = None) -> int | None:
    """Append ONE message to a thread, bump ``updated_at``, and accept an open ticket.

    A message that carries a ``discord_message_id`` the thread already holds is a NO-OP that answers
    ``None`` — the unique index plus ``ON CONFLICT … DO NOTHING`` is what makes the channel mirror
    idempotent: the bot inserts its own channel post WITH the id it got back, so the mirror's second
    sighting of that message inserts nothing instead of duplicating the thread.

    A message written by a STAFF member takes an ``open`` ticket to ``accepted`` in the same
    transaction, stamped with the actor's name — a console reply, a Discord reply and a hidden note
    all count, and a reporter's own message never does because the author kind is decided by the
    caller's scope, not by the words. The update is CONDITIONAL (``status = 'open'`` and no
    ``closed_at``), so a second staff message cannot move the stamp of the first.
    """
    if discord_message_id is not None:
        await cur.execute(
            "INSERT INTO tk_ticket_messages (ticket_id, author_key, author_name, author_kind, "
            "hidden, body, source, discord_message_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (discord_message_id) WHERE discord_message_id IS NOT NULL DO NOTHING "
            "RETURNING id",
            (ticket_id, author_key, author_name, author_kind, hidden, body, source,
             discord_message_id))
    else:
        await cur.execute(
            "INSERT INTO tk_ticket_messages (ticket_id, author_key, author_name, author_kind, "
            "hidden, body, source) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (ticket_id, author_key, author_name, author_kind, hidden, body, source))
    row = await cur.fetchone()
    if not row:
        return None
    message_id = int(row["id"] if isinstance(row, dict) else row[0])
    await cur.execute(
        f"UPDATE tk_tickets SET updated_at = {NOW_UTC} WHERE id = %s", (ticket_id,))
    if author_kind == AUTHOR_STAFF:
        await cur.execute(
            f"UPDATE tk_tickets SET status = %s, accepted_at = {NOW_UTC}, accepted_by = %s "
            "WHERE id = %s AND status = %s AND closed_at IS NULL",
            (STATUS_ACCEPTED, author_name, ticket_id, STATUS_OPEN))
    return message_id


async def add_attachment(cur: Any, ticket_id: int, *, message_id: int | None, uploader_key: str,
                         uploader_name: str, filename: str, stored_name: str, size_bytes: int,
                         mime: str = "") -> int:
    """Insert ONE file row under the message that carries it, and answer its id.

    The row is what a render reads and what a wipe stamps; the bytes are already on disk by the time
    this runs, so a row can only ever describe a file that exists.
    """
    await cur.execute(
        "INSERT INTO tk_ticket_attachments (ticket_id, message_id, uploader_key, uploader_name, "
        "filename, stored_name, size_bytes, mime) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
        "RETURNING id",
        (ticket_id, message_id, uploader_key, uploader_name, filename, stored_name,
         int(size_bytes), mime or ""))
    row = await cur.fetchone()
    return int(row["id"] if isinstance(row, dict) else row[0])


async def _wipe_attachments(cur: Any, ticket_id: int) -> list[str]:
    """Stamp every attachment of one ticket as wiped and answer the names to unlink.

    Read first, then stamp: the caller unlinks what this call returned, so it can only ever remove
    files whose rows were stamped in its own transaction.
    """
    await cur.execute(
        "SELECT stored_name FROM tk_ticket_attachments "
        "WHERE ticket_id = %s AND wiped_at IS NULL", (ticket_id,))
    names = []
    for row in await cur.fetchall():
        value = row.get("stored_name") if isinstance(row, dict) else row[0]
        if value:
            names.append(str(value))
    if names:
        await cur.execute(
            f"UPDATE tk_ticket_attachments SET wiped_at = {NOW_UTC} "
            "WHERE ticket_id = %s AND wiped_at IS NULL", (ticket_id,))
    return names


async def close_ticket(conn: Any, ticket_id: int, *, closed_by: str,
                       resolution: str = "", resolution_hidden: bool = False) -> list[str] | None:
    """Close ONE ticket, freeze its transcript and wipe its files — ``None`` when already closed.

    The conditional ``UPDATE … WHERE closed_at IS NULL`` is the whole concurrency rule: two staff
    pressing Close at the same moment produce ONE closed row and ONE snapshot, and the loser gets
    ``None`` (which the action renders as a typed refusal). The snapshot is taken through the SAME
    cursor inside the SAME transaction, so a close either lands with its record or not at all.

    ``resolution_hidden`` is written by the SAME statement that stamps ``closed_at``: whether the
    closing words stay staff-only is part of the close, not a second write that could land without
    it. The default ``False`` therefore CLEARS the flag on any row it closes.

    The files are stamped as WIPED before the snapshot is taken, so the frozen record still carries
    their names and sizes with the "removed" flag, and the names are answered for the caller to
    unlink once the transaction has committed.
    """
    from psycopg.rows import dict_row

    sql = (
        "UPDATE tk_tickets SET status = %s, closed_at = " + NOW_UTC + ", closed_by = %s, "
        "resolution = %s, resolution_hidden = %s, updated_at = " + NOW_UTC + " "
        "WHERE id = %s AND closed_at IS NULL RETURNING id"
    )
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, (STATUS_CLOSED, closed_by, resolution or "", bool(resolution_hidden),
                                ticket_id))
        row = await cur.fetchone()
        if not row:
            return None
        wiped = await _wipe_attachments(cur, ticket_id)
        record = await transcript.live(cur, ticket_id)
        await cur.execute("UPDATE tk_tickets SET transcript = %s WHERE id = %s",
                          (Jsonb(record), ticket_id))
    return wiped


async def forward_ticket(cur: Any, ticket_id: int, *, to_name: str) -> dict | None:
    """Move ONE ticket's responsible member to *to_name* — the row after the move, or ``None``.

    ``accepted_by`` / ``accepted_at`` ARE the responsible member (the staff member who answered
    first), so a forward rewrites that one stamp instead of adding a second field beside it: one fact
    stored once cannot drift.

    The move is ONE statement, conditional on the ticket not being closed, and it is run under the
    caller's row lock (``reads.lock_ticket``, taken first on the same cursor): two staff forwarding
    the same ticket at once serialise on that row, so the second one's update lands on the first
    one's result instead of both overwriting from a stale read.

    ``None`` means the row was not there or was already closed — the caller turns that into its own
    refusal, so this function never decides a message.
    """
    await cur.execute(
        f"UPDATE tk_tickets SET accepted_by = %s, accepted_at = {NOW_UTC} "
        "WHERE id = %s AND closed_at IS NULL RETURNING id",
        (to_name, int(ticket_id)))
    return await cur.fetchone()


async def mark_seen(cur: Any, ticket_id: int, viewer_key: str) -> None:
    """Record that *viewer_key* has read *ticket_id* now — the unread badge's only writer."""
    await cur.execute(
        f"INSERT INTO tk_ticket_views (ticket_id, viewer_key, seen_at) VALUES (%s, %s, {NOW_UTC}) "
        "ON CONFLICT (ticket_id, viewer_key) DO UPDATE SET seen_at = " + NOW_UTC,
        (ticket_id, viewer_key))


async def set_discord_channel(cur: Any, ticket_id: int, channel_id: int | None,
                              guild_id: int | None = None) -> None:
    """Store (or clear) the ticket's Discord channel — the restart-safe handle on the thread."""
    await cur.execute(
        "UPDATE tk_tickets SET discord_channel_id = %s, discord_guild_id = %s, updated_at = "
        + NOW_UTC + " WHERE id = %s", (channel_id, guild_id, ticket_id))


async def purge_ticket(conn: Any, ticket_id: int) -> list[dict] | None:
    """Delete ONE closed ticket with its thread, its file rows and its views — the names to unlink.

    ``None`` means nothing was deleted: no such id, or a row that is not ``closed`` — the delete of
    the ticket itself is CONDITIONAL (``AND status = 'closed'``) and runs LAST, so a ticket a member
    reopened between the candidate read and this call keeps its whole thread.

    The order is leaves-up and states every table it empties instead of leaning on the foreign keys'
    ``ON DELETE CASCADE``: the stored names are READ first (they are the caller's post-commit work),
    then the views, the file rows, the messages, and the ticket. Each name travels with its
    ``wiped_at``, because the caller must tell the two apart afterwards: a wiped row whose byte is
    gone is what a close leaves behind (nothing to do), while an unwiped one whose byte is gone is a
    file that went missing under the desk. The bytes stay on disk until the caller's transaction has
    committed, so a purge that fails halfway removes nothing at all.
    """
    from psycopg.rows import dict_row

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT stored_name, wiped_at FROM tk_ticket_attachments WHERE ticket_id = %s",
            (int(ticket_id),))
        names: list[dict] = []
        for row in await cur.fetchall():
            value = row.get("stored_name") if isinstance(row, dict) else row[0]
            if value:
                names.append({"stored_name": str(value),
                              "wiped": (row.get("wiped_at") if isinstance(row, dict) else row[1])
                              is not None})
        await cur.execute("DELETE FROM tk_ticket_views WHERE ticket_id = %s", (int(ticket_id),))
        await cur.execute("DELETE FROM tk_ticket_attachments WHERE ticket_id = %s",
                          (int(ticket_id),))
        await cur.execute("DELETE FROM tk_ticket_messages WHERE ticket_id = %s", (int(ticket_id),))
        await cur.execute("DELETE FROM tk_tickets WHERE id = %s AND status = %s RETURNING id",
                          (int(ticket_id), STATUS_CLOSED))
        if not await cur.fetchone():
            return None
    return names
