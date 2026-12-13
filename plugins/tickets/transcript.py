"""The transcript: one JSON-safe snapshot of a thread, and the ONE audience filter over it.

The snapshot is written once, inside the transaction that sets ``closed_at``, so the conditional
``UPDATE … WHERE closed_at IS NULL`` is what guarantees exactly one record per ticket. After close it
is served from the row; while the ticket is open the SAME assembler renders the live rows, so
"open" and "closed" cannot drift — they are one shape produced by one function.

Everything in a snapshot is JSON-safe (:func:`_jsonable`): the record is bound as ``Jsonb``, and a
``datetime`` that reached ``json.dumps`` would raise inside the driver and turn a close into a log
line. Timestamps therefore travel as ISO-8601 strings and a ``Decimal`` as its exact string, and the
rendering surfaces read the same values in every language, on every transport.

:func:`audience` is the ONE filter both retrieval paths use: a hidden staff note is dropped for a
reporter whether the ticket is open or closed, and a ticket closed with ``resolution_hidden``
reaches a reporter without its ``resolution`` key — the same key, removed on both paths.
"""
from __future__ import annotations

import datetime
import decimal
from typing import Any, Iterable, Mapping

from psycopg.rows import dict_row

from . import reads


def _jsonable(value: Any) -> Any:
    """*value* with every non-JSON type converted: datetimes to ISO-8601, decimals to their string."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return str(value)


def attachments_of(message: int | None, files: Iterable[Mapping[str, Any]]) -> list[dict]:
    """The attachments of ONE message, as a render needs them: name, size and whether it is gone.

    A wiped file is still listed — a closed conversation keeps the NAME of what was sent, with the
    fact that the bytes were removed when the ticket was closed.

    The stored mime rides the row when the store recorded one, so a surface can draw the row as a
    picture instead of a link; a row the store holds no mime for carries none.
    """
    if message is None:
        return []
    listed: list[dict] = []
    for row in files:
        if row.get("message_id") != message:
            continue
        entry = {"filename": str(row.get("filename") or ""),
                 "size_bytes": int(row.get("size_bytes") or 0),
                 "wiped": row.get("wiped_at") is not None}
        mime = str(row.get("mime") or "").strip()
        if mime:
            entry["mime"] = mime
        listed.append(entry)
    return listed


def announce(ticket: Mapping[str, Any] | None, messages: Iterable[Mapping[str, Any]],
             files: Iterable[Mapping[str, Any]]) -> dict:
    """The ONE rendered shape of a thread: every message with its own attachments.

    Both retrieval paths build their record through this function, so a live thread and a frozen one
    cannot drift: the difference between them is WHERE the rows came from, never how they read.
    """
    rows = [dict(row) for row in messages]
    held = [dict(row) for row in files]
    for row in rows:
        row["attachments"] = attachments_of(row.get("id"), held)
    return {"ticket": dict(ticket) if isinstance(ticket, Mapping) else None, "messages": rows}


async def live(cur: Any, ticket_id: int) -> dict:
    """The transcript SHAPE built from the live rows: ``{"ticket": {...}, "messages": [...]}``.

    Hidden messages are included — the record is the whole conversation, and the audience filter is
    applied when it is READ (:func:`audience`), never when it is taken. Each message carries its own
    attachments, so a surface renders the files of a message without a second query.
    """
    ticket = await reads.ticket(cur, ticket_id)
    rows = await reads.messages(cur, ticket_id)
    files = await reads.attachments(cur, ticket_id)
    return _jsonable(announce(ticket, rows, files))


async def snapshot(conn: Any, ticket_id: int) -> dict:
    """The transcript of *ticket_id*, read through its own cursor on *conn*."""
    async with conn.cursor(row_factory=dict_row) as cur:
        return await live(cur, ticket_id)


def audience(record: Mapping[str, Any] | None, *, staff: bool) -> dict:
    """*record* rendered for one audience: a hidden row never reaches a reporter.

    The returned dict is a copy — the stored record is never mutated by a render. A record that is
    not a mapping answers an empty shape, so a caller renders "no thread" instead of failing.

    Two things are withheld from a reporter and nothing else is touched: a message flagged
    ``hidden`` (a staff note), and the ticket's ``resolution`` when the row carries
    ``resolution_hidden`` — the key is REMOVED from the ticket mapping, so a surface that renders
    ``ticket.resolution`` renders nothing at all rather than an empty sentence. Staff see both. The
    same function filters the frozen record and the live thread, so the two cannot disagree.
    """
    if not isinstance(record, Mapping):
        return {"ticket": None, "messages": []}
    rows = [dict(row) for row in (record.get("messages") or ()) if isinstance(row, Mapping)]
    for row in rows:
        # a record frozen before the desk carried files has no key at all: a render must still read
        # its messages, so the shape is stated here rather than left to each template
        row.setdefault("attachments", [])
    if not staff:
        rows = [row for row in rows if not row.get("hidden")]
    rendered = dict(record)
    rendered["messages"] = rows
    ticket = rendered.get("ticket")
    if not staff and isinstance(ticket, Mapping) and ticket.get("resolution_hidden"):
        withheld = dict(ticket)
        withheld.pop("resolution", None)
        rendered["ticket"] = withheld
    return rendered


def is_hidden(message: Mapping[str, Any] | None) -> bool:
    """Whether one message row is a staff note."""
    return bool(isinstance(message, Mapping) and message.get("hidden"))
