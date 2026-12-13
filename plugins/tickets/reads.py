"""Every SELECT of the ticket desk. No module here writes.

The functions take a CURSOR the caller opened (``conn.cursor(row_factory=dict_row)``), so the row
mode is decided once at the call site and every read answers mappings. The pool is the caller's
(``ctx.read_pool``): for the console that is the webservice's own pool, for every other transport the
node's, which is what keeps a page from drawing the bot's connections.

Column lists are explicit rather than ``*``: a payload's shape is then stated in one place, and a
column added for a later slice cannot leak into a REST answer by accident. ``transcript`` is the one
exception — it is the frozen record and is read on its own (:func:`transcript_of`).
"""
from __future__ import annotations

from typing import Any, Iterable, Sequence

TICKET_COLUMNS = (
    "id, ticket_type, scope_token, site_key, server_name, subject, reporter_key, "
    "reporter_discord_id, reporter_name, reporter_ucid, status, opened_at, updated_at, "
    "accepted_at, accepted_by, closed_at, closed_by, resolution, resolution_hidden, "
    "discord_channel_id, discord_guild_id"
)

MESSAGE_COLUMNS = (
    "id, ticket_id, author_key, author_name, author_kind, hidden, body, source, "
    "discord_message_id, created_at"
)

ATTACHMENT_COLUMNS = (
    "id, ticket_id, message_id, uploader_key, uploader_name, filename, stored_name, size_bytes, "
    "mime, created_at, wiped_at"
)


def _scope_filter(tokens: Iterable[str | None] | None, column: str = "scope_token") -> tuple[str, list]:
    """``(sql fragment, params)`` for the scope filter, or ``("", [])`` when nothing is filtered.

    ``tokens is None`` means "the caller sees everything" (an unscoped scope), and then no predicate
    is added at all. Otherwise the fragment is an allow-list, with ``NULL`` (the untagged bucket)
    allowed only when the caller's scope accepted it — that decision is
    :func:`plugins.tickets.policy.visible_tokens`' and is never re-derived here.
    """
    if tokens is None:
        return "", []
    allow_none = False
    named: list[str] = []
    for token in tokens:
        if token is None:
            allow_none = True
        else:
            named.append(str(token))
    if not named and not allow_none:
        return " AND FALSE", []
    parts: list[str] = []
    params: list[Any] = []
    if named:
        parts.append(f"{column} = ANY(%s)")
        params.append(named)
    if allow_none:
        parts.append(f"{column} IS NULL")
    return " AND (" + " OR ".join(parts) + ")", params


async def ticket(cur: Any, ticket_id: int) -> dict | None:
    """ONE ticket row, or ``None`` when no such id exists."""
    await cur.execute(f"SELECT {TICKET_COLUMNS} FROM tk_tickets WHERE id = %s", (ticket_id,))
    return await cur.fetchone()


async def lock_ticket(cur: Any, ticket_id: int) -> dict | None:
    """Take the ticket's ROW LOCK and answer the row it locked, or ``None`` when no such id exists.

    The row is ANSWERED, not just locked, because every rule it serialises is read from it
    afterwards: ``closed_at`` for the state a reply must not land in, ``status`` for whether a
    responsible member exists at all (a forward has nothing to move on an ``open`` ticket), and the
    attachment count for the per-ticket cap. A ``SELECT … FOR UPDATE`` that has to wait for a
    concurrent ``UPDATE`` of the same row returns the row as that other transaction left it, so the
    caller's read of ``closed_at`` is the committed state and never a value from before the wait.

    It must be taken BEFORE those reads, on the same cursor, inside the same transaction.
    """
    await cur.execute(
        "SELECT id, status, closed_at FROM tk_tickets WHERE id = %s FOR UPDATE", (ticket_id,))
    return await cur.fetchone()


async def transcript_of(cur: Any, ticket_id: int) -> dict | None:
    """The frozen transcript of *ticket_id*, or ``None`` while the ticket is still open."""
    await cur.execute("SELECT transcript FROM tk_tickets WHERE id = %s", (ticket_id,))
    row = await cur.fetchone()
    if not row:
        return None
    value = row.get("transcript") if isinstance(row, dict) else row[0]
    return value if isinstance(value, dict) else None


async def messages(cur: Any, ticket_id: int) -> list[dict]:
    """Every message of one thread, oldest first — hidden rows INCLUDED; filtering is the caller's."""
    await cur.execute(
        f"SELECT {MESSAGE_COLUMNS} FROM tk_ticket_messages WHERE ticket_id = %s "
        "ORDER BY created_at, id", (ticket_id,))
    return [dict(row) for row in await cur.fetchall()]


async def attachments(cur: Any, ticket_id: int) -> list[dict]:
    """Every file row of one ticket, oldest first — the WIPED ones included; a render decides."""
    await cur.execute(
        f"SELECT {ATTACHMENT_COLUMNS} FROM tk_ticket_attachments WHERE ticket_id = %s "
        "ORDER BY created_at, id", (ticket_id,))
    return [dict(row) for row in await cur.fetchall()]


async def attachment_count(cur: Any, ticket_id: int) -> int:
    """How many attachments a ticket still HOLDS — the per-ticket cap's counter.

    Wiped rows are not counted: the cap bounds the disk, and a closed ticket's bytes are gone.
    """
    await cur.execute(
        "SELECT COUNT(*) AS count FROM tk_ticket_attachments "
        "WHERE ticket_id = %s AND wiped_at IS NULL", (ticket_id,))
    row = await cur.fetchone()
    if not row:
        return 0
    value = row.get("count") if isinstance(row, dict) else row[0]
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


async def ucid_for_discord(cur: Any, discord_id: int) -> str | None:
    """The UCID the roster links to *discord_id*, or ``None`` when nobody is linked.

    The same link the bot's own member lookup reads (``core/data/member.py``): the ``players`` row
    whose ``discord_id`` is this snowflake, with a MANUAL link winning over an automatic one.
    """
    await cur.execute(
        "SELECT p.ucid FROM players p WHERE p.discord_id = %s ORDER BY p.manual DESC LIMIT 1",
        (int(discord_id),))
    row = await cur.fetchone()
    if not row:
        return None
    value = row.get("ucid") if isinstance(row, dict) else row[0]
    return str(value) if value else None


async def player_for_discord(cur: Any, discord_id: int) -> dict | None:
    """The roster player *discord_id* is linked to — ``{"ucid", "name"}`` — or ``None``.

    The SAME row :func:`ucid_for_discord` reads and the same ordering rule: the ``players`` row whose
    ``discord_id`` is this snowflake, a MANUAL link winning over an automatic one. One statement, one
    row; a row carrying no ``ucid`` is nobody linked, exactly as the ucid-only read answers.
    """
    await cur.execute(
        "SELECT p.ucid, p.name FROM players p WHERE p.discord_id = %s "
        "ORDER BY p.manual DESC LIMIT 1", (int(discord_id),))
    row = await cur.fetchone()
    if not row:
        return None
    if isinstance(row, dict):
        ucid, name = row.get("ucid"), row.get("name")
    else:
        ucid, name = row[0], row[1]
    if not ucid:
        return None
    return {"ucid": str(ucid), "name": str(name or "")}


#: What a caller's own wildcard characters are escaped with inside a search pattern. Any character
#: that has a meaning in a ``LIKE`` pattern — ``%``, ``_`` and the escape character itself — is then
#: a LITERAL, so a search for ``100%`` finds that and not the whole table.
LIKE_ESCAPE = "!"


def _like_value(value: str) -> str:
    """*value* as the inside of a pattern: its own wildcards neutralised, everything else literal."""
    return (str(value).replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
            .replace("%", LIKE_ESCAPE + "%")
            .replace("_", LIKE_ESCAPE + "_"))


def _inbox_filter(*, reporter_key: str | None, query: str | None,
                  tokens: Iterable[str | None] | None,
                  include_hidden: bool = True) -> tuple[str, list[Any]]:
    """The ``WHERE`` fragment both the rows and the counts read, minus the status predicate.

    Written ONCE so the tickets a viewer is shown and the figures printed beside them cannot
    disagree about which tickets exist for that viewer: the scope allow-list comes from
    :func:`_scope_filter`, the reporter and the search from here.

    The search matches SEVEN things — the reporter's name, key, ucid and the decimal text of their
    Discord id; the subject; the name of the roster player linked by the reporter's ucid; and any
    message body in the ticket's thread — because those are the facts the page prints. The whole
    pattern (``%term%``) is ONE value bound once per column, and never a literal ``%`` in the text.

    ``include_hidden`` decides whether a message body search may read a HIDDEN note. A note is
    staff-only, so a caller who may not see one must not FIND a ticket by a word only that note
    holds: with ``include_hidden=False`` the message predicate carries ``AND NOT m.hidden``.
    """
    sql = ""
    values: list[Any] = []
    if reporter_key is not None:
        sql += " AND reporter_key = %s"
        values.append(reporter_key)
    if query:
        # ONE pattern, bound once per column and subquery it searches; the value carries the
        # wildcards, so the statement text holds no literal ``%`` for the driver to read as a
        # placeholder. The term's own ``%`` / ``_`` stay literal through the declared escape.
        pattern = f"%{_like_value(query)}%"
        like = f"ILIKE %s ESCAPE '{LIKE_ESCAPE}'"
        visible = "" if include_hidden else " AND NOT m.hidden"
        sql += (
            f" AND (reporter_name {like}"
            f" OR reporter_key {like}"
            f" OR reporter_ucid {like}"
            f" OR CAST(reporter_discord_id AS TEXT) LIKE %s ESCAPE '{LIKE_ESCAPE}'"
            f" OR subject {like}"
            f" OR (SELECT p.name FROM players p WHERE p.ucid = t.reporter_ucid"
            f" ORDER BY p.manual DESC LIMIT 1) {like}"
            f" OR EXISTS (SELECT 1 FROM tk_ticket_messages m"
            f" WHERE m.ticket_id = t.id AND m.body {like}{visible}))")
        values.extend([pattern] * 7)
    fragment, params = _scope_filter(tokens)
    return sql + fragment, values + params


async def _status_totals(cur: Any, *, reporter_key: str | None,
                         tokens: Iterable[str | None] | None) -> dict[str, int]:
    """How many tickets of EACH status the viewer's scope holds — the inbox chips' own figures.

    The rows of an inbox are one PAGE (bounded by ``limit``), so a figure counted from them reports
    the window rather than the desk. This answer comes from the table itself, grouped by ``status``,
    under the same scope fragment the rows read (:func:`_inbox_filter`). No search term is applied:
    the figures state how many tickets exist in the view a viewer may see, and a narrow search must
    not make them smaller than the truth.
    """
    where, values = _inbox_filter(reporter_key=reporter_key, query=None, tokens=tokens)
    await cur.execute(
        f"SELECT status, COUNT(*) AS count FROM tk_tickets WHERE TRUE{where} GROUP BY status",
        tuple(values))
    totals: dict[str, int] = {}
    for row in await cur.fetchall():
        status = row.get("status") if isinstance(row, dict) else row[0]
        count = row.get("count") if isinstance(row, dict) else row[1]
        try:
            totals[str(status or "")] = int(count or 0)
        except (TypeError, ValueError):
            continue
    return totals


async def list_tickets(cur: Any, *, status: str | None = None,
                       statuses: Sequence[str] | None = None,
                       reporter_key: str | None = None, query: str | None = None,
                       tokens: Iterable[str | None] | None = None, limit: int = 50,
                       counts: bool = False, include_hidden: bool = True,
                       ) -> list[dict] | tuple[list[dict], dict[str, int]]:
    """The inbox: tickets of ONE STATUS or of SEVERAL, one reporter's, one search term, scoped.

    ``statuses`` REPLACES ``status`` when it is given (``status = ANY(%s)``) and is what a page that
    carries the working states together reads; ``status`` keeps answering exactly as it always has
    for every single-status caller. Neither given is every status.

    ``query`` is ONE bound parameter matched against SEVEN facts of a ticket — ``reporter_name``,
    ``reporter_key``, ``reporter_ucid`` and ``reporter_discord_id`` (through a text cast), the
    ``subject``, the name of the roster player linked by the reporter's ucid, and the body of any
    message in the thread — so a name, a snowflake, a UCID, a subject line and a word from the
    conversation all find the same ticket. The whole pattern is bound once per column and never
    interpolated, its own ``%`` / ``_`` escaped (:func:`_like_value`) before the wildcards wrap it,
    so a search for a wildcard character matches that character. ``subject`` and the linked player's
    name are matched case-insensitively like the reporter's text; the Discord id is matched as
    decimal text.

    ``include_hidden`` states whether the caller may READ a hidden note, and only decides whether
    the message-body part of the search can see one (:func:`_inbox_filter`). It never widens the
    rows: hidden messages are filtered by the caller of :func:`messages`, not here.

    ``counts=True`` answers ``(rows, {status: total})``: the rows as always, beside how many tickets
    of EACH status the same filter holds (:func:`_status_totals`). Both statements are built from
    :func:`_inbox_filter` on the same cursor, so a page cannot print a figure its own read would
    contradict. ``counts=False`` answers the rows alone.
    """
    where, values = _inbox_filter(reporter_key=reporter_key, query=query, tokens=tokens,
                                  include_hidden=include_hidden)
    sql = f"SELECT {TICKET_COLUMNS} FROM tk_tickets t WHERE"
    head: list[Any] = []
    if statuses is not None:
        sql += " status = ANY(%s)"
        head.append([str(value) for value in statuses])
    elif status is not None:
        sql += " status = %s"
        head.append(status)
    else:
        sql += " TRUE"
    sql += where + " ORDER BY updated_at DESC, id DESC LIMIT %s"
    head.extend(values)
    head.append(int(limit))
    await cur.execute(sql, tuple(head))
    rows = [dict(row) for row in await cur.fetchall()]
    if not counts:
        return rows
    return rows, await _status_totals(cur, reporter_key=reporter_key, tokens=tokens)


async def distinct_scope_tokens(cur: Any) -> list[str | None]:
    """Every distinct ``scope_token`` the table holds — what the inbox filter is computed over."""
    await cur.execute("SELECT DISTINCT scope_token FROM tk_tickets")
    tokens: list[str | None] = []
    for row in await cur.fetchall():
        value = row.get("scope_token") if isinstance(row, dict) else row[0]
        tokens.append(str(value) if value else None)
    return tokens


#: The quiet-time expression, spelled ONCE: the newest message a PERSON wrote on a ticket, and —
#: for a ticket no person has written on — the moment it was opened. A ``system`` row is the desk
#: talking (a forward's notice, the auto-close warning itself), never somebody answering, and a
#: warning that counted as activity would postpone its own deadline by ``warn_days``.
LAST_ANSWER = (
    "COALESCE((SELECT MAX(m.created_at) FROM tk_ticket_messages m "
    "WHERE m.ticket_id = t.id AND m.author_kind <> 'system'), t.opened_at)"
)


async def quiet_tickets(cur: Any, *, days: int, limit: int, max_days: int | None = None,
                        ticket_id: int | None = None) -> list[dict]:
    """Tickets whose last answer is at least *days* old — the auto-close sweep's candidates.

    Only ``open`` and ``accepted`` tickets are candidates: a closed one is a finished conversation
    and is never touched. ``days`` is measured from :data:`LAST_ANSWER`, so the two states of the
    silence are the same rule — a ticket nobody ever answered is measured from ``opened_at``.

    ``max_days`` bounds the quiet time from ABOVE (``last_answer`` newer than that many days ago):
    the warning phase asks for "the tickets that are due a warning but not yet due a close", so a
    backlog cannot receive a warning and its close in the same run.

    ``ticket_id`` narrows the same statement to ONE ticket — how a phase re-checks its decision
    under the ticket's row lock, with the identical rule the candidate read used.

    Oldest silence first, ``limit`` rows at most: one sweep works off a bounded batch.
    """
    sql = (
        "SELECT a.id, a.last_answer FROM ("
        "SELECT t.id AS id, " + LAST_ANSWER + " AS last_answer FROM tk_tickets t "
        "WHERE t.status IN ('open', 'accepted')"
    )
    values: list[Any] = []
    if ticket_id is not None:
        sql += " AND t.id = %s"
        values.append(int(ticket_id))
    sql += ") a"
    sql += " WHERE a.last_answer <= (now() AT TIME ZONE 'utc') - make_interval(days => %s)"
    values.append(int(days))
    if max_days is not None:
        sql += " AND a.last_answer > (now() AT TIME ZONE 'utc') - make_interval(days => %s)"
        values.append(int(max_days))
    sql += " ORDER BY a.last_answer, a.id LIMIT %s"
    values.append(int(limit))
    await cur.execute(sql, tuple(values))
    return [dict(row) for row in await cur.fetchall()]


async def warned_since_last_answer(cur: Any, ticket_id: int, *, key: str) -> bool:
    """Whether *ticket_id* already carries the desk's warning for its CURRENT silence.

    The warning is a ``system`` row written under *key*; it belongs to the silence that was running
    when it was written, so a warning older than the newest answer is a warning for a silence that
    has since ended — and the ticket may be warned again the next time it goes quiet.
    """
    await cur.execute(
        "SELECT EXISTS (SELECT 1 FROM tk_ticket_messages w "
        "WHERE w.ticket_id = %s AND w.author_kind = 'system' AND w.author_key = %s "
        "AND w.created_at > COALESCE((SELECT MAX(m.created_at) FROM tk_ticket_messages m "
        "WHERE m.ticket_id = %s AND m.author_kind <> 'system'), "
        "(SELECT t.opened_at FROM tk_tickets t WHERE t.id = %s))) AS warned",
        (int(ticket_id), str(key), int(ticket_id), int(ticket_id)))
    row = await cur.fetchone()
    if not row:
        return False
    value = row.get("warned") if isinstance(row, dict) else row[0]
    return bool(value)


async def retention_tickets(cur: Any, *, days: int, limit: int) -> list[dict]:
    """Closed tickets *days* past their close — what the retention sweep purges, oldest first.

    ``closed_at`` is the clock, never ``updated_at``: a ticket is kept for its window from the
    moment it was closed. A row with no ``closed_at`` cannot be measured and is left alone.
    """
    await cur.execute(
        "SELECT id, closed_at FROM tk_tickets "
        "WHERE status = 'closed' AND closed_at IS NOT NULL "
        "AND closed_at <= (now() AT TIME ZONE 'utc') - make_interval(days => %s) "
        "ORDER BY closed_at, id LIMIT %s",
        (int(days), int(limit)))
    return [dict(row) for row in await cur.fetchall()]


async def unread(cur: Any, *, viewer_key: str, tokens: Iterable[str | None] | None = None,
                 limit: int = 50) -> list[dict]:
    """Tickets still holding work, carrying a message newer than *viewer_key*'s own ``seen_at``.

    Every status but ``closed`` counts: accepting a ticket is the START of the answer, so a badge
    that only read ``open`` would go quiet exactly while somebody is working the ticket.

    A ticket the viewer has never opened has no ``tk_ticket_views`` row, and then EVERY message
    counts — which is the honest answer for a queue nobody has looked at. The viewer's own messages
    never make a ticket unread.
    """
    fragment, params = _scope_filter(tokens, column="t.scope_token")
    sql = (
        "SELECT t.id, t.subject, t.scope_token, t.updated_at, MAX(m.created_at) AS last_message "
        "FROM tk_tickets t "
        "LEFT JOIN tk_ticket_views v ON v.ticket_id = t.id AND v.viewer_key = %s "
        "JOIN tk_ticket_messages m ON m.ticket_id = t.id "
        "WHERE t.status IN ('open', 'accepted') AND NOT m.hidden AND m.author_key <> %s"
        "  AND (v.seen_at IS NULL OR m.created_at > v.seen_at)"
    )
    values: list[Any] = [viewer_key, viewer_key]
    sql += fragment
    values.extend(params)
    sql += " GROUP BY t.id, t.subject, t.scope_token, t.updated_at ORDER BY last_message DESC LIMIT %s"
    values.append(int(limit))
    await cur.execute(sql, tuple(values))
    return [dict(row) for row in await cur.fetchall()]


async def unread_mine(cur: Any, *, viewer_key: str, reporter_key: str) -> int:
    """How many of *reporter_key*'s OWN tickets hold an answer newer than *viewer_key*'s last look.

    The reporter's Support badge: one NUMBER, not a page of rows. Two things separate it from
    :func:`unread`, both deliberate — the rows are the caller's own tickets (``reporter_key``) and
    the answer is a count.

    The marker is the SAME one the staff badge reads: this viewer's ``tk_ticket_views.seen_at``, so a
    ticket opened on any surface clears both badges at once. An answer is a STAFF message the
    reporter can see: a hidden staff note and a ``system`` line (a forward's own notice) are not
    answers, and a reporter's own message is the reporter talking to themselves.

    Every non-closed status counts, exactly like the staff badge — accepting a ticket is the START of
    the answer, and a closed ticket is a finished conversation. ``DISTINCT`` because a ticket with
    three unread answers is still one ticket to open.
    """
    await cur.execute(
        "SELECT COUNT(DISTINCT t.id) AS count FROM tk_tickets t "
        "LEFT JOIN tk_ticket_views v ON v.ticket_id = t.id AND v.viewer_key = %s "
        "JOIN tk_ticket_messages m ON m.ticket_id = t.id "
        "WHERE t.reporter_key = %s AND t.status IN ('open', 'accepted') "
        "AND m.author_kind = 'staff' AND NOT m.hidden "
        "AND (v.seen_at IS NULL OR m.created_at > v.seen_at)",
        (viewer_key, reporter_key))
    row = await cur.fetchone()
    if not row:
        return 0
    value = row.get("count") if isinstance(row, dict) else row[0]
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
