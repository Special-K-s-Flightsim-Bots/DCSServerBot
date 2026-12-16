"""The ticket desk's eight actions: the registry they fill, the scope they obey, the record they keep.

Pinned here, against a stateful double of the driver's own shape:

* the eight bare qualnames are in ``core.actions._ACTIONS`` with their kinds (three writes, five
  reads), so ``call_action``/``read_action`` reach them and nothing imports the plugin;
* a reporter's ``get_ticket`` and ``ticket_transcript`` never carry a hidden staff note, while a
  staff caller in scope does — on an OPEN and on a CLOSED ticket, through the one audience filter;
* ``close_ticket`` is CONDITIONAL: the second close is a typed refusal and exactly one snapshot
  exists, bound as ``Jsonb`` (a bare ``dict`` raises inside the driver and the write silently never
  happens);
* scope: a manager of one queue cannot read another queue's ticket — neither through an action nor by
  forging ``scope_token`` on ``open_ticket``, where an unknown token is a typed refusal;
* STAFF IS THE PERSON'S: a scope built from a site's ``group_role`` binding (``policy.site_scope``)
  is never staff whatever queue it names, while the console's own manager scope of that same token
  is — and the site page's identity-only context still resolves the reporter's own ticket;
* the CLOSE statement is pinned on its clause (``AND closed_at IS NULL``), not on its prefix: the
  double refuses a close that would let a second closer win the race;
* ``ticket_types`` answers ``[]`` with a WARNING when the config list is unusable, never an exception;
* ACCEPT: the first message a staff member writes in a ticket's scope — a console reply, a Discord
  reply or a hidden note — flips ``open`` to ``accepted`` and stamps the actor, on the SAME
  statement path that inserts the message; the reporter's own message never accepts, and a second
  staff message never moves the stamp;
* ATTACHMENTS: a file an action stores is a row AND a file; a refused file takes the whole call down
  (nothing written at all) instead of a ticket with its attachment silently dropped; closing wipes
  the files and stamps the rows inside the close, and the frozen transcript keeps the NAME and its
  size with the "removed" flag;
* the row LOCK: every reply takes the ticket's row lock before it reads ``closed_at``, so a reply
  either lands before a close or is refused after it — never with a file the wipe did not stamp;
* the unread badge covers every NON-CLOSED status, so a ticket does not go quiet the moment it is
  accepted;
* ``reporter_ucid`` is filled when the reporter's Discord id resolves to a linked player, and a
  caller that resolves to nobody is stored as NULL rather than refused.


THE DOUBLE IS NOT A DATABASE. It models the statements' SEMANTICS (the conditional update, the unique
discord id, the scope allow-list) so the action-level contracts are exercised without a PostgreSQL —
but every statement it is handed is first PARSED BY THE DRIVER'S OWN PLACEHOLDER READER
(``_driver_query``: ``psycopg._queries.PostgresQuery.convert``), so a statement psycopg would refuse is
refused here too, with no server involved. The statements are still only REPLAYED by a real server on a
live install. The double models the two other driver refusals this slice depends on: a result set is
only available for a SELECT, and the transcript parameter must be a ``Jsonb``.
"""
from __future__ import annotations

import importlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from psycopg import ProgrammingError
from psycopg._queries import PostgresQuery
from psycopg.adapt import Transformer

from core.actions import (
    ACTION_KIND_READ,
    ACTION_KIND_WRITE,
    TRANSPORT_DISCORD,
    TRANSPORT_PLUGIN,
    TRANSPORT_SERVICE,
    TRANSPORT_WEB,
    ActionContext,
    ActionResult,
    action_registry,
    kind_of,
)
import plugins.tickets.actions as ticket_actions
from plugins.tickets import const, files, gate, policy, reads, transcript, types
from services.webservice.scope import Scope

#: The repository root — the sample and the schema are files, and their keys are asserted here.
_REPO_ROOT = Path(__file__).resolve().parent.parent


def upload(name: str, data: bytes = b"payload", **kwargs) -> "files.Upload":
    """One incoming file, in the one shape the store reads."""
    return files.Upload(filename=name, data=data, **kwargs)

#: The three writes and six reads, by the kind each declares.
WRITES = ("open_ticket", "post_ticket_reply", "close_ticket")
READS = ("list_tickets", "get_ticket", "ticket_transcript", "ticket_unread", "ticket_unread_mine",
         "ticket_types")

STAFF = frozenset({"Admin"})
MANAGER_A = frozenset({"Host A"})
MANAGER_B = frozenset({"Host B"})

TYPES_CONFIG = {
    "types": [
        {"id": "bug", "label": "Bug report", "help": "Something is broken."},
        {"id": "ban", "label": "Ban appeal", "help": "Attach the ban reason."},
    ]
}


# --------------------------------------------------------------------------- the driver's double

#: The two shapes a status predicate takes in this plugin's SQL: an allow-list and one value.
_STATUS_IN = re.compile(r"t\.status\s+IN\s*\(([^)]*)\)", re.IGNORECASE)
_STATUS_ONE = re.compile(r"t\.status\s*=\s*'([^']+)'", re.IGNORECASE)

#: The escape character a ``LIKE`` clause of a statement declares — the double matches patterns with
#: the SAME semantics the server would, so a value that was never escaped really does go wild here.
_LIKE_ESCAPE = re.compile(r"ESCAPE\s+'([^'])'", re.IGNORECASE)


def _driver_query(statement: str, params=None) -> PostgresQuery:
    """*statement* parsed by the DRIVER's own placeholder reader — the check a real execute runs first.

    ``PostgresQuery.convert`` is what psycopg calls before a server sees anything: it reads the QUERY
    TEXT for placeholders, so a literal ``%`` in it is refused as a malformed placeholder even when the
    statement is otherwise valid SQL. Running it here means the double refuses exactly what the driver
    refuses, with no database — the failure mode that made a search read as "no ticket found" is now a
    test failure.

    The converted query is answered: its ``query`` is the text with ``$n`` placeholders, which is what
    the statement-acceptance pins read.
    """
    query = PostgresQuery(Transformer())
    query.convert(statement, tuple(params) if params is not None else None)
    return query


def _like_matcher(statement: str):
    """``(pattern, value) -> bool`` with SQL ``LIKE`` semantics and the statement's own escape.

    Faithful on purpose: ``%`` matches anything, ``_`` matches one character, and the declared escape
    makes the character after it literal. A search term that reached the statement unescaped is
    therefore a WILDCARD here, exactly as it would be on the server.
    """
    found = _LIKE_ESCAPE.search(statement)
    escape = found.group(1) if found else "\\"

    def compile_pattern(pattern: str) -> re.Pattern:
        body: list[str] = []
        index = 0
        while index < len(pattern):
            char = pattern[index]
            if char == escape and index + 1 < len(pattern):
                body.append(re.escape(pattern[index + 1]))
                index += 2
                continue
            if char == "%":
                body.append(".*")
            elif char == "_":
                body.append(".")
            else:
                body.append(re.escape(char))
            index += 1
        return re.compile("^" + "".join(body) + "$", re.IGNORECASE | re.DOTALL)

    def matches(pattern: str, value: str) -> bool:
        return bool(compile_pattern(pattern).match(str(value)))

    return matches


def _unread_statuses(statement: str) -> set[str]:
    """The statuses the UNREAD statement accepts — read from its own SQL, never assumed.

    A double that hard-coded "everything but closed" would keep passing while the statement narrowed
    itself back to ``status = 'open'``, which is exactly the regression the badge pins exist for.
    """
    found = _STATUS_IN.search(statement)
    if found:
        return {part.strip().strip("'") for part in found.group(1).split(",") if part.strip()}
    single = _STATUS_ONE.search(statement)
    assert single, f"the unread statement states no status predicate: {statement}"
    return {single.group(1)}


class _Cursor:
    """Executes the ticket desk's statements against an in-memory store.

    ONE cursor shape for every call: ``execute`` decides what the statement does, ``fetchone`` answers
    the single row a write returns through ``RETURNING`` (``None`` when it changed nothing), and
    ``fetchall`` answers a read. A statement that is not a SELECT leaves ``fetchall`` empty, which is
    what a real driver answers for a write without ``RETURNING`` — the refusal the pins must not hide.
    """

    def __init__(self, store):
        self.store = store
        self._one = None
        self._rows: list = []
        self._is_select = False
        self.queries: list[str] = []

    async def execute(self, sql, params=None):
        statement = " ".join(str(sql).split())
        self.queries.append(statement)
        self.store.statements.append(statement)
        params = tuple(params or ())
        # EVERY statement this double is handed is parsed by the driver's own reader FIRST, so a
        # statement psycopg would refuse (a literal ``%`` read as a placeholder) fails here instead of
        # passing a shape assertion and failing on the operator's install.
        _driver_query(statement, params)
        self._one = None
        self._rows = []
        self._is_select = statement.upper().startswith("SELECT")
        if self._is_select:
            self._read(statement, params)
        else:
            self._write(statement, params)
        return self

    # -- writes
    def _write(self, statement: str, params: tuple) -> None:
        if statement.startswith("INSERT INTO tk_tickets "):
            self._one = {"id": self.store.add_ticket(*params)}
        elif statement.startswith("INSERT INTO tk_ticket_messages"):
            self._one = self.store.add_message(statement, params)
        elif statement.startswith("INSERT INTO tk_ticket_views"):
            self.store.views[(params[0], params[1])] = True
            self.store.mark_seen(params[0], params[1])
            self._one = {"ticket_id": params[0]}
        elif statement.startswith("UPDATE tk_tickets SET updated_at"):
            self.store.touch(int(params[-1]))
        elif statement.startswith("UPDATE tk_tickets SET accepted_by"):
            # the FORWARD: one statement, conditional on the ticket still being open-ended
            assert statement.endswith("WHERE id = %s AND closed_at IS NULL RETURNING id"), (
                "the forward is conditional: the statement must carry 'AND closed_at IS NULL'")
            self._one = self.store.forward(params)
        elif statement.startswith("UPDATE tk_ticket_attachments SET wiped_at"):
            self.store.wipe_attachments(int(params[0]))
            self._one = None
        elif statement.startswith("INSERT INTO tk_ticket_attachments"):
            self._one = self.store.add_attachment(params)
        elif "accepted_at" in statement and statement.startswith("UPDATE tk_tickets SET status"):
            # the accept is CONDITIONAL too: a closed or already-accepted row is left alone, and the
            # status it accepts FROM is a parameter rather than a literal
            assert statement.endswith(
                "WHERE id = %s AND status = %s AND closed_at IS NULL"), (
                "the accept is conditional: the statement must carry 'AND status = %s "
                "AND closed_at IS NULL'")
            self._one = self.store.accept(params)
        elif statement.startswith("UPDATE tk_tickets SET status"):
            # the CONDITION is the rule: without it a second closer wins the race and writes a
            # second snapshot, which the row-level semantics below cannot show on their own
            assert statement.endswith(
                "WHERE id = %s AND closed_at IS NULL RETURNING id"), (
                "the close is conditional: the statement must carry 'AND closed_at IS NULL'")
            self._one = self.store.close(int(params[-1]), params)
        elif statement.startswith("UPDATE tk_tickets SET transcript"):
            self.store.set_transcript(int(params[-1]), params[0])
            self._one = {"id": params[-1]}
        elif statement.startswith("UPDATE tk_tickets SET discord_channel_id"):
            self.store.channel[int(params[-1])] = (params[0], params[1])
            row = self.store.tickets.get(int(params[-1]))
            if row is not None:                 # the row IS the ticket: the handle lands on it
                row["discord_channel_id"] = params[0]
                row["discord_guild_id"] = params[1]
        elif statement.startswith("DELETE FROM tk_ticket_views"):
            self.store.purge_views(int(params[0]))
        elif statement.startswith("DELETE FROM tk_ticket_attachments"):
            self.store.purge_attachments(int(params[0]))
        elif statement.startswith("DELETE FROM tk_ticket_messages"):
            self.store.purge_messages(int(params[0]))
        elif statement.startswith("DELETE FROM tk_tickets"):
            # the delete of the ticket itself is CONDITIONAL on the row still being closed, and it
            # runs LAST: a reopened ticket keeps its whole thread
            assert statement.endswith("WHERE id = %s AND status = %s RETURNING id"), (
                "the purge is conditional: the statement must carry 'AND status = %s'")
            self._one = self.store.purge_ticket(int(params[0]), params[1])
        else:  # pragma: no cover - a statement the double does not model is a pin that must be read
            raise AssertionError(f"unmodelled write: {statement}")

    # -- reads
    def _read(self, statement: str, params: tuple) -> None:
        if statement.startswith("SELECT DISTINCT scope_token"):
            self._rows = [{"scope_token": token} for token in self.store.scope_tokens()]
        elif statement.startswith("SELECT a.id, a.last_answer FROM ("):
            self._rows = self.store.quiet(params, statement)
        elif statement.startswith("SELECT EXISTS (SELECT 1 FROM tk_ticket_messages w"):
            self._rows = [{"warned": self.store.warned(params, statement)}]
            self._one = self._rows[0]
        elif statement.startswith("SELECT id, closed_at FROM tk_tickets"):
            self._rows = self.store.expired(params, statement)
        elif statement.startswith("SELECT stored_name FROM tk_ticket_attachments"):
            self._rows = [{"stored_name": name}
                          for name in self.store.unwiped_names(int(params[0]))]
        elif statement.startswith("SELECT stored_name, wiped_at FROM tk_ticket_attachments"):
            self._rows = self.store.stored_names(int(params[0]))
        elif statement.startswith("SELECT COUNT(*) AS count FROM tk_ticket_attachments"):
            self._rows = [{"count": len(self.store.unwiped_names(int(params[0])))}]
            self._one = self._rows[0]
        elif "FROM tk_ticket_attachments WHERE ticket_id" in statement:
            self._rows = self.store.attachments_of(int(params[0]))
        elif statement.startswith("SELECT p.ucid FROM players"):
            ucid = self.store.players.get(int(params[0]))
            self._rows = [{"ucid": ucid}] if ucid else []
            self._one = self._rows[0] if self._rows else None
        elif "FROM tk_ticket_messages WHERE ticket_id" in statement:
            self._rows = self.store.messages_of(int(params[0]))
        elif statement.startswith("SELECT transcript FROM tk_tickets"):
            row = self.store.tickets.get(int(params[0]))
            self._rows = [{"transcript": row["transcript"]}] if row else []
            self._one = self._rows[0] if self._rows else None
        elif statement.startswith("SELECT status, COUNT(*) AS count FROM tk_tickets"):
            self._rows = self.store.counted(params, statement)
        elif statement.startswith("SELECT COUNT(DISTINCT t.id) AS count FROM tk_tickets"):
            self._rows = [{"count": self.store.unread_mine(params, statement)}]
            self._one = self._rows[0]
        elif "FROM tk_tickets WHERE id = %s" in statement:
            if "FOR UPDATE" in statement.upper() and self.store.on_lock is not None:
                self.store.on_lock(self.store)   # what a waiting FOR UPDATE finds on its return
            row = self.store.tickets.get(int(params[0]))
            self._rows = [_public(row)] if row else []
            self._one = self._rows[0] if self._rows else None
        elif statement.startswith("SELECT id, ticket_type"):
            self._rows = self.store.listed(params, statement)
        elif statement.startswith("SELECT t.id, t.subject"):
            self._rows = self.store.unread(params, statement)
        else:  # pragma: no cover
            raise AssertionError(f"unmodelled read: {statement}")

    async def fetchone(self):
        return self._one

    async def fetchall(self):
        assert self._is_select, "the last operation didn't produce records"
        return list(self._rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Store:
    """The in-memory tables plus the rules the statements rely on."""

    def __init__(self):
        self.tickets: dict[int, dict] = {}
        self.messages: list[dict] = []
        self.attachments: list[dict] = []
        self.views: dict[tuple[int, str], bool] = {}
        #: when each viewer last looked: ``(ticket_id, viewer_key) -> len(messages)`` at that moment,
        #: which is the ``seen_at`` ordering the badge compares a message against
        self.seen: dict[tuple[int, str], int] = {}
        self.channel: dict[int, tuple] = {}
        #: the ``players`` roster as the link lookup sees it: ``discord_id -> ucid``
        self.players: dict[int, str] = {}
        #: the roster rows the linked-NAME search reads: ``{"ucid", "name", "manual"}`` per player
        self.roster: list[dict] = []
        #: a hook the FOR UPDATE read runs before it answers — the OTHER transaction committing
        self.on_lock = None
        #: the sweep's clock. The double has no ``now()``: this is what ``(now() AT TIME ZONE 'utc')``
        #: answers, so a test states the silence and the retention window as dates rather than waiting.
        self.now = datetime(2026, 6, 1, 12, 0, 0)
        #: tickets whose row a concurrent transaction holds — the purge of these raises like a lock
        self.locked: set[int] = set()
        self.statements: list[str] = []
        self.transcript_params: list = []
        self._sequence = 0
        self._order = 0

    # -- the writes the actions perform
    def _stamp(self) -> str:
        """The timestamp of the next row: the store's clock plus this store's write order.

        Seconds past ``now`` keep the rows ordered by time without a real clock, and stay values
        ``datetime.fromisoformat`` answers — which is what lets the sweep's date arithmetic read a
        row back exactly as the SQL's ``now()`` comparison would.
        """
        return (self.now + timedelta(seconds=self._sequence)).isoformat()

    def add_ticket(self, ticket_type, scope_token, site_key, server_name, subject, reporter_key,
                   reporter_discord_id, reporter_name, reporter_ucid) -> int:
        self._sequence += 1
        self._order += 1
        ticket_id = self._sequence
        self.tickets[ticket_id] = {
            "id": ticket_id, "ticket_type": ticket_type, "scope_token": scope_token,
            "site_key": site_key, "server_name": server_name, "subject": subject,
            "reporter_key": reporter_key,
            "reporter_discord_id": reporter_discord_id, "reporter_name": reporter_name,
            "reporter_ucid": reporter_ucid, "status": "open", "opened_at": self._stamp(),
            "updated_at": self._stamp(), "accepted_at": None, "accepted_by": None,
            "closed_at": None, "closed_by": None,
            "resolution": None, "resolution_hidden": False,
            "discord_channel_id": None, "discord_guild_id": None,
            "transcript": None, "_order": self._order,
        }
        return ticket_id

    def add_message(self, statement: str, params: tuple):
        with_discord = "discord_message_id" in statement
        ticket_id, author_key, author_name, author_kind = params[0], params[1], params[2], params[3]
        if with_discord:
            hidden, body, source, discord_id = params[4], params[5], params[6], params[7]
            if discord_id is not None and any(row.get("discord_message_id") == discord_id
                                              for row in self.messages):
                return None                      # ON CONFLICT ... DO NOTHING
        else:
            hidden, body, source, discord_id = params[4], params[5], params[6], None
        self._sequence += 1
        self.messages.append({
            "id": self._sequence, "ticket_id": ticket_id, "author_key": author_key,
            "author_name": author_name, "author_kind": author_kind, "hidden": bool(hidden),
            "body": body, "source": source, "discord_message_id": discord_id,
            "created_at": self._stamp(),
        })
        return {"id": self._sequence}

    def touch(self, ticket_id: int) -> None:
        self._order += 1
        row = self.tickets.get(ticket_id)
        if row:
            row["_order"] = self._order

    def close(self, ticket_id: int, params: tuple):
        row = self.tickets.get(ticket_id)
        if row is None or row["closed_at"] is not None:
            return None                          # the conditional UPDATE matched nothing
        row["status"] = "closed"
        row["closed_at"] = "2026-01-02T00:00:00"
        row["closed_by"] = params[1]
        row["resolution"] = params[2]
        row["resolution_hidden"] = bool(params[3])
        self.touch(ticket_id)
        return {"id": ticket_id}

    def forward(self, params: tuple):
        """The CONDITIONAL forward: ``accepted_by``/``accepted_at`` move, or nothing does."""
        name, ticket_id = params[0], int(params[-1])
        row = self.tickets.get(ticket_id)
        if row is None or row["closed_at"] is not None:
            return None
        row["accepted_by"] = name
        row["accepted_at"] = "2026-01-03T00:00:00"
        return {"id": ticket_id, "accepted_by": name, "accepted_at": row["accepted_at"]}

    def accept(self, params: tuple):
        """The CONDITIONAL accept: only an OPEN ticket is stamped, and only once."""
        name, ticket_id, expected = params[1], int(params[2]), params[3]
        row = self.tickets.get(ticket_id)
        if row is None or row["status"] != expected or row["closed_at"] is not None:
            return None
        row["status"] = "accepted"
        row["accepted_at"] = "2026-01-01T00:30:00"
        row["accepted_by"] = name
        return {"id": ticket_id}

    def add_attachment(self, params: tuple) -> dict:
        self._sequence += 1
        ticket_id, message_id, uploader_key, uploader_name, filename, stored_name, size, mime = \
            params[:8]
        self.attachments.append({
            "id": self._sequence, "ticket_id": ticket_id, "message_id": message_id,
            "uploader_key": uploader_key, "uploader_name": uploader_name, "filename": filename,
            "stored_name": stored_name, "size_bytes": size, "mime": mime,
            "created_at": self._stamp(), "wiped_at": None,
        })
        return {"id": self._sequence}

    def attachments_of(self, ticket_id: int) -> list[dict]:
        return [dict(row) for row in self.attachments if row["ticket_id"] == ticket_id]

    def unwiped_names(self, ticket_id: int) -> list[str]:
        return [row["stored_name"] for row in self.attachments_of(ticket_id)
                if row["wiped_at"] is None]

    def stored_names(self, ticket_id: int) -> list[dict]:
        """Every stored name of a ticket with the row's own ``wiped_at`` — the purge's work list."""
        return [{"stored_name": row["stored_name"], "wiped_at": row["wiped_at"]}
                for row in self.attachments_of(ticket_id)]

    def wipe_attachments(self, ticket_id: int) -> None:
        for row in self.attachments:               # the ROWS, not the copies ``attachments_of`` answers
            if row["ticket_id"] == ticket_id and row["wiped_at"] is None:
                row["wiped_at"] = "2026-01-02T00:00:00"

    def set_transcript(self, ticket_id: int, value) -> None:
        self.transcript_params.append(value)
        self.tickets[ticket_id]["transcript"] = _payload(value)

    # -- the reads
    def messages_of(self, ticket_id: int) -> list[dict]:
        return [dict(row) for row in self.messages if row["ticket_id"] == ticket_id]

    def scope_tokens(self) -> list:
        seen = []
        for row in self.tickets.values():
            token = row["scope_token"]
            if token not in seen:
                seen.append(token)
        return seen

    def linked_name(self, ticket: dict, statement: str) -> str | None:
        """The roster name the ticket's ``reporter_ucid`` links to — the statement's own scalar query.

        ``ORDER BY p.manual DESC LIMIT 1`` is modelled from the statement itself, so a manual link
        really does win over an automatic one here: a double that always took the first row would
        keep passing while the subquery lost its ordering.
        """
        ucid = ticket.get("reporter_ucid")
        rows = [row for row in self.roster if ucid and row.get("ucid") == ucid]
        if not rows:
            return None
        if "ORDER BY p.manual DESC" in statement:
            rows = sorted(rows, key=lambda row: bool(row.get("manual")), reverse=True)
        return rows[0].get("name")

    def link_player(self, ucid: str, name: str, *, discord_id: int | None = None,
                    manual: bool = False) -> None:
        """Seed one ``players`` row: the linked-name search reads it, and so does the ucid lookup."""
        self.roster.append({"ucid": ucid, "name": name, "manual": bool(manual)})
        if discord_id is not None:
            self.players[int(discord_id)] = ucid

    def searched(self, ticket: dict, pattern: str, statement: str) -> bool:
        """Whether the ticket MATCHES the statement's own search clause, fact by fact.

        ``pattern`` is the value the statement BOUND — the whole ``%term%``, wildcards and escapes
        included — so the double matches what the server would rather than re-wrapping the term.

        Every searched fact is taken from the statement: the reporter's name, key, ucid and decimal
        Discord id, the subject, the linked player's name, and the message bodies — the last with
        the statement's own visibility rule (``AND NOT m.hidden`` when it carries one). A double
        with a fixed list of columns would keep passing while the statement lost one of them.
        """
        match = _like_matcher(statement)

        def hit(value) -> bool:
            return value is not None and match(pattern, str(value))

        if "reporter_name ILIKE" in statement and hit(ticket.get("reporter_name")) \
                or "reporter_key ILIKE" in statement and hit(ticket.get("reporter_key")) \
                or "reporter_ucid ILIKE" in statement and hit(ticket.get("reporter_ucid")) \
                or "CAST(reporter_discord_id AS TEXT)" in statement \
                and hit(ticket.get("reporter_discord_id")):
            return True
        if "subject ILIKE" in statement and hit(ticket.get("subject")):
            return True
        if "FROM players p WHERE p.ucid = t.reporter_ucid" in statement \
                and hit(self.linked_name(ticket, statement)):
            return True
        if "FROM tk_ticket_messages m" in statement:
            hidden_ok = "NOT m.hidden" not in statement
            bodies = [row["body"] for row in self.messages
                      if row["ticket_id"] == ticket["id"] and (hidden_ok or not row["hidden"])]
            if any(hit(body or "") for body in bodies):
                return True
        return False

    def listed(self, params: tuple, statement: str) -> list[dict]:
        """One page of the inbox: the status (or statuses) filter, the reporter, the search, scope.

        The parameters are read in the order the statement binds them, so the double exercises the
        REAL clause rather than guessing what a value was: the status set first, then an optional
        ``reporter_key``, then the search pattern (bound once per fact it searches), then the scope
        allow-list, and the limit last. The number of binds is counted from the statement's own
        ``LIKE %s`` occurrences, so a search that grew a column binds one more value here without
        any change to this parser.
        """
        values = list(params[1:])
        limit = int(values.pop())
        head = params[0]
        if isinstance(head, (list, tuple, set, frozenset)):
            statuses = {str(value) for value in head}
        else:
            statuses = {str(head)}
        rows = [row for row in self.tickets.values() if row["status"] in statuses]
        reporter_key = None
        if "reporter_key = %s" in statement:
            reporter_key = values.pop(0) if values else None
        if re.search(r"LIKE\s+%s", statement, re.IGNORECASE):
            pattern = str(values.pop(0)) if values else ""
            # one bind per searched fact: reporter_name, reporter_key, reporter_ucid, the Discord id
            # cast, the subject, the linked player's name, the message body
            binds = len(re.findall(r"LIKE\s+%s", statement, re.IGNORECASE))
            values = values[max(binds - 1, 0):]
            if pattern:
                rows = [row for row in rows if self.searched(row, pattern, statement)]
        if reporter_key is not None:
            rows = [row for row in rows if row["reporter_key"] == reporter_key]
        allowed = None
        for value in values:
            if isinstance(value, (list, tuple)):
                allowed = list(value)
        if allowed is not None:
            rows = [row for row in rows if row["scope_token"] in allowed]
        elif " AND FALSE" in statement:
            rows = []
        rows.sort(key=lambda row: (row["_order"], row["id"]), reverse=True)
        return [_public(row) for row in rows[:limit]]

    def counted(self, params: tuple, statement: str) -> list[dict]:
        """One row per status: how many tickets the viewer may see hold that status.

        The bound values are read in the statement's own order — an optional ``reporter_key``, then
        the scope allow-list — so the counts exercise the REAL scope clause rather than a guess.
        """
        values = list(params)
        rows = list(self.tickets.values())
        if "reporter_key = %s" in statement:
            reporter_key = values.pop(0) if values else None
            rows = [row for row in rows if row["reporter_key"] == reporter_key]
        allowed = None
        for value in values:
            if isinstance(value, (list, tuple)):
                allowed = list(value)
        if allowed is not None:
            rows = [row for row in rows if row["scope_token"] in allowed]
        elif " AND FALSE" in statement:
            rows = []
        totals: dict[str, int] = {}
        for row in rows:
            totals[row["status"]] = totals.get(row["status"], 0) + 1
        return [{"status": status, "count": total} for status, total in sorted(totals.items())]

    def mark_seen(self, ticket_id: int, viewer_key: str) -> None:
        """Record what the viewer's look covers: the messages that exist at this moment.

        The double has no clock, so the count of messages written so far IS the ordering a real
        ``seen_at`` timestamp carries: a message appended afterwards is newer than the look.
        """
        self.seen[(ticket_id, viewer_key)] = len(self.messages)

    def unread_mine(self, params: tuple, statement: str) -> int:
        """The reporter's own badge: their tickets with a VISIBLE staff answer they have not seen.

        Every clause is taken from the STATEMENT, never assumed: which statuses count, whether the
        rows are one reporter's, whether only staff messages are answers, whether a hidden one is
        excluded, and whether the viewer's own look is compared at all. A double that hard-coded
        those would keep passing while the statement lost one of them.
        """
        viewer = params[0]
        reporter_key = params[1] if "t.reporter_key = %s" in statement else None
        statuses = _unread_statuses(statement)
        staff_only = "m.author_kind = 'staff'" in statement
        visible_only = "NOT m.hidden" in statement
        unseen_only = "m.created_at > v.seen_at" in statement
        position = {message["id"]: index for index, message in enumerate(self.messages)}
        count = 0
        for row in self.tickets.values():
            if reporter_key is not None and row["reporter_key"] != reporter_key:
                continue
            if row["status"] not in statuses:
                continue
            candidates = [message for message in self.messages_of(row["id"])
                          if (not staff_only or message["author_kind"] == "staff")
                          and (not visible_only or not message["hidden"])]
            if not candidates:
                continue
            if not unseen_only:
                count += 1
                continue
            seen_at = self.seen.get((row["id"], viewer))
            if seen_at is None or any(position[message["id"]] >= seen_at
                                      for message in candidates):
                count += 1
        return count

    # -- the sweep's reads, each computed from the STATEMENT's own clauses
    def last_answer(self, ticket_id: int, statement: str = "") -> datetime | None:
        """The newest message a PERSON wrote on *ticket_id*, or ``None`` when nobody has.

        WHICH rows count is read from the statement: a statement without
        ``author_kind <> 'system'`` counts the desk's own lines too, exactly as the server would, so
        a warning that starts postponing its own deadline fails a pin here.
        """
        ignore_system = "author_kind <> 'system'" in statement
        moments = [_moment(row["created_at"]) for row in self.messages_of(ticket_id)
                   if not ignore_system or row["author_kind"] != "system"]
        found = [moment for moment in moments if moment is not None]
        return max(found) if found else None

    def quiet(self, params: tuple, statement: str) -> list[dict]:
        """The auto-close candidates: quiet age, its upper bound and the batch, read from the SQL.

        Every clause is taken from the STATEMENT — which statuses are candidates, whether the read
        is narrowed to one ticket, whether the quiet time is bounded from above, and the limit — so
        a statement that lost one of them fails a pin instead of quietly answering more tickets.
        """
        values = list(params)
        only = int(values.pop(0)) if " AND t.id = %s" in statement else None
        days = int(values.pop(0))
        max_days = int(values.pop(0)) if "a.last_answer >" in statement else None
        limit = int(values.pop(0))
        statuses = _unread_statuses(statement)
        rows = []
        for row in self.tickets.values():
            if row["status"] not in statuses:
                continue
            if only is not None and row["id"] != only:
                continue
            last = self.last_answer(row["id"], statement) or _moment(row["opened_at"])
            if last is None or last > self.now - timedelta(days=days):
                continue
            if max_days is not None and last <= self.now - timedelta(days=max_days):
                continue
            rows.append({"id": row["id"], "last_answer": last})
        rows.sort(key=lambda entry: (entry["last_answer"], entry["id"]))
        return rows[:limit]

    def warned(self, params: tuple, statement: str) -> bool:
        """Whether the CURRENT silence of a ticket already carries the desk's warning."""
        ticket_id, key = int(params[0]), str(params[1])
        row = self.tickets.get(ticket_id)
        if row is None:
            return False
        last = self.last_answer(ticket_id, statement) or _moment(row["opened_at"])
        for message in self.messages_of(ticket_id):
            if message["author_kind"] != "system" or message["author_key"] != key:
                continue
            moment = _moment(message["created_at"])
            if moment is not None and (last is None or moment > last):
                return True
        return False

    def expired(self, params: tuple, statement: str) -> list[dict]:
        """The closed tickets past their retention window, oldest close first."""
        days, limit = int(params[0]), int(params[1])
        rows = []
        for row in self.tickets.values():
            if row["status"] != "closed" or not row.get("closed_at"):
                continue
            closed = _moment(row["closed_at"])
            if closed is None or closed > self.now - timedelta(days=days):
                continue
            rows.append({"id": row["id"], "closed_at": row["closed_at"]})
        rows.sort(key=lambda entry: (_moment(entry["closed_at"]), entry["id"]))
        return rows[:limit]

    # -- the purge: children before the parent, and the parent only while it is still closed
    def purge_views(self, ticket_id: int) -> None:
        for key in [key for key in self.views if key[0] == ticket_id]:
            del self.views[key]
        for key in [key for key in self.seen if key[0] == ticket_id]:
            del self.seen[key]

    def purge_attachments(self, ticket_id: int) -> None:
        self.attachments = [row for row in self.attachments if row["ticket_id"] != ticket_id]

    def purge_messages(self, ticket_id: int) -> None:
        self.messages = [row for row in self.messages if row["ticket_id"] != ticket_id]

    def purge_ticket(self, ticket_id: int, expected: str):
        """The CONDITIONAL delete of the ticket itself — a reopened row keeps its whole thread."""
        if ticket_id in self.locked:
            raise RuntimeError("could not obtain lock on row in relation \"tk_tickets\"")
        row = self.tickets.get(ticket_id)
        if row is None or row["status"] != expected:
            return None
        del self.tickets[ticket_id]
        return {"id": ticket_id}

    def unread(self, params: tuple, statement: str) -> list[dict]:
        viewer = params[0]
        statuses = _unread_statuses(statement)
        rest = list(params[2:])
        allowed = None
        for value in rest:
            if isinstance(value, (list, tuple)):
                allowed = list(value)
        rows = []
        for row in self.tickets.values():
            if row["status"] not in statuses:
                continue
            if allowed is not None and row["scope_token"] not in allowed:
                continue
            foreign = [message for message in self.messages_of(row["id"])
                       if not message["hidden"] and message["author_key"] != viewer]
            if foreign:
                rows.append({"id": row["id"], "subject": row["subject"],
                             "scope_token": row["scope_token"],
                             "updated_at": row["updated_at"],
                             "last_message": foreign[-1]["created_at"]})
        return rows


def _payload(value):
    """The JSON value a bound parameter carries — a ``Jsonb`` is unwrapped, a bare dict is NOT."""
    assert not isinstance(value, dict), (
        "the transcript was bound as a bare dict: psycopg raises 'cannot adapt type dict' and the "
        "write silently never happens")
    return getattr(value, "obj", None) if not isinstance(value, (str, bytes)) else json.loads(value)


def _moment(value) -> datetime | None:
    """A stored timestamp as a ``datetime``, or ``None`` when there is none to read.

    The double keeps the timestamps a row carries (ISO text, or a ``datetime`` a test set), so the
    quiet age and the retention window are computed the way the SQL's ``now()`` arithmetic would be.
    """
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _public(row: dict) -> dict:
    return {key: value for key, value in row.items() if not key.startswith("_")}


class _Connection:
    def __init__(self, store):
        self.store = store

    def cursor(self, row_factory=None):
        return _Cursor(self.store)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self, store):
        self.store = store

    def connection(self):
        return _Connection(self.store)


class _Node:
    """The process node a context reads its default pool from (unused when the pool is set)."""

    apool = None


class _Bus:
    servers: dict = {}


class _AuditBot:
    """A bot that can POSITIVELY record an audit entry — ``core.actions.can_record_audit`` asks."""

    def __init__(self):
        self.entries: list[tuple] = []

    async def audit(self, event, server=None, actor=None):
        self.entries.append((event, server, actor))


@pytest.fixture
def store() -> _Store:
    return _Store()


@pytest.fixture
def pool(store) -> _Pool:
    return _Pool(store)


@pytest.fixture
def bot(monkeypatch) -> _AuditBot:
    """A bot the audit seam resolves, so a write's ``data['audit']`` is a real verdict."""
    stub = _AuditBot()
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: stub)
    return stub


@pytest.fixture(autouse=True)
def fleet(monkeypatch) -> set:
    """The live fleet's ``managed_by`` values — the only queues ``open_ticket`` accepts."""
    tokens = {"Host A", "Host B"}
    monkeypatch.setattr(policy, "known_scope_tokens", lambda: set(tokens))
    return tokens


@pytest.fixture
def config(monkeypatch, tmp_path) -> dict:
    """The plugin config the actions read: one usable type list, and a store this test owns.

    The attachment root is a per-test directory on purpose: the shipped default is a relative path
    under the process's working directory, so a test that stored a file without this would write
    into the repository.
    """
    resolved = {**TYPES_CONFIG, "attachments": {"dir": str(tmp_path / "attachments")}}
    monkeypatch.setattr(types, "plugin_config", lambda: dict(resolved))
    return resolved


@pytest.fixture
def store_root(config):
    """The attachment store the configured root names, as a :class:`pathlib.Path`."""
    from pathlib import Path

    return Path(config["attachments"]["dir"])


def make_ctx(pool, *, transport=TRANSPORT_WEB, backend="local", subject="specialk",
             roles=(), scope=None, display="Special K") -> ActionContext:
    ctx = ActionContext(node=_Node(), bus=_Bus())
    ctx._transport = transport
    ctx._audit_backend = backend
    ctx._audit_subject = subject
    ctx._audit_user = display
    ctx._roles = frozenset(roles)
    ctx._scope = scope
    ctx._db_pool = pool
    return ctx


def reporter(pool, *, scope=None, subject="reporter") -> ActionContext:
    """A signed-in member with NO staff role, whose scope matches no queue."""
    if scope is None:
        scope = Scope.restricted(("Reporter",))
    return make_ctx(pool, subject=subject, scope=scope)


def site(pool, *, subject="visitor") -> ActionContext:
    """The site page's context: the visitor's IDENTITY alone, no scope and no roles."""
    return make_ctx(pool, subject=subject, roles=(), scope=None)


def staff(pool, *, scope=None) -> ActionContext:
    """A ``DCS Admin`` — staff, and scoped to what they manage."""
    return make_ctx(pool, roles=("DCS Admin",), subject="staffer",
                    scope=scope or Scope.cluster(("Host A",)))


async def open_one(pool, bot, *, scope_token=None, subject="SRS-1", ticket_type="bug",
                   ctx=None) -> int:
    """File one ticket and answer its id."""
    caller = ctx if ctx is not None else reporter(pool)
    result = await ticket_actions.open_ticket(caller, ticket_type=ticket_type, subject=subject,
                                              body="Something is wrong.", scope_token=scope_token)
    assert result.success, result.message
    return int(result.data["ticket_id"])


# ------------------------------------------------------------------------- 1. the registry census

@pytest.fixture
def installed() -> dict:
    """Import the plugin's ``actions.py`` so its decorators run, and hand back the registry.

    The suite's autouse fixture empties ``core.actions._ACTIONS`` and drops the plugin ``*.actions``
    modules before every test, so the import here is a real one — exactly what
    ``discover_actions`` does on a live install.
    """
    importlib.import_module("plugins.tickets.actions")
    return action_registry()


def test_the_eight_actions_are_registered_under_their_bare_names(installed):
    """``core.actions`` keys on ``__qualname__``, so each name must be module-level and BARE."""
    for name in WRITES + READS:
        assert name in installed, f"{name} is not in the action registry"
        assert installed[name].__qualname__ == name, f"{name} is not a bare module-level name"
        assert installed[name].__module__ == "plugins.tickets.actions"


def test_the_three_writes_and_five_reads_declare_their_kind(installed):
    """A read marked write would demand an audit it has none of; a write marked read would skip it."""
    for name in WRITES:
        assert kind_of(name) == ACTION_KIND_WRITE, f"{name} must be a WRITE"
    for name in READS:
        assert kind_of(name) == ACTION_KIND_READ, f"{name} must be a READ"


def test_no_registered_action_collides_with_one_of_ours(installed):
    """The registry is one flat namespace: a name reused by another plugin would silently win."""
    for name in WRITES + READS:
        assert installed[name].__module__ == "plugins.tickets.actions", \
            f"{name} is registered by another module"


# ------------------------------------------------------------------- 2. hidden rows, two surfaces

@pytest.mark.asyncio
async def test_a_reporter_never_receives_a_hidden_note_and_staff_do(pool, store, bot, config):
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    staffer = staff(pool)
    note = await ticket_actions.post_ticket_reply(staffer, ticket_id=ticket_id,
                                                  body="internal note", hidden=True)
    assert note.success, note.message

    mine = await ticket_actions.get_ticket(reporter(pool), ticket_id=ticket_id)
    assert mine.success
    assert not any(row["hidden"] for row in mine.data["messages"])

    theirs = await ticket_actions.get_ticket(staffer, ticket_id=ticket_id)
    assert theirs.success
    assert sum(1 for row in theirs.data["messages"] if row["hidden"]) == 1


@pytest.mark.asyncio
async def test_the_closed_transcript_drops_the_note_for_a_reporter_too(pool, store, bot, config):
    """The audience filter is ONE function: a closed record is no more generous than a live thread."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    staffer = staff(pool)
    assert (await ticket_actions.post_ticket_reply(staffer, ticket_id=ticket_id, body="note",
                                                   hidden=True)).success
    assert (await ticket_actions.close_ticket(staffer, ticket_id=ticket_id,
                                              resolution="done")).success

    mine = await ticket_actions.ticket_transcript(reporter(pool), ticket_id=ticket_id)
    assert mine.success
    assert mine.data["frozen"] is True
    assert mine.data["messages"], "the reporter must still see the conversation"
    assert not any(row["hidden"] for row in mine.data["messages"])

    theirs = await ticket_actions.ticket_transcript(staffer, ticket_id=ticket_id)
    assert any(row["hidden"] for row in theirs.data["messages"])


# ---------------------------------------------------------------- 3. the close is conditional

@pytest.mark.asyncio
async def test_a_second_close_is_a_typed_refusal_and_leaves_one_snapshot(pool, store, bot, config):
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    staffer = staff(pool)

    first = await ticket_actions.close_ticket(staffer, ticket_id=ticket_id, resolution="done")
    assert first.success, first.message
    second = await ticket_actions.close_ticket(staffer, ticket_id=ticket_id, resolution="again")

    assert second.success is False
    assert second.message == ticket_actions.ALREADY_CLOSED.format(ticket_id)
    assert len(store.transcript_params) == 1, "a second close wrote a second snapshot"


@pytest.mark.asyncio
async def test_the_close_statement_carries_its_conditional_clause(pool, store, bot, config):
    """``AND closed_at IS NULL`` is the concurrency rule, so a pin must read the CLAUSE, not a prefix.

    With the clause gone the second close would UPDATE a closed row and freeze a second snapshot;
    the row-level double alone cannot show that, which is why the statement itself is pinned here and
    in the cursor (``_Cursor._write``) that replays every write.
    """
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    assert (await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id)).success

    closing = [row for row in store.statements if row.startswith("UPDATE tk_tickets SET status")]
    assert len(closing) == 1, "a close issued more than one closing statement"
    assert "WHERE id = %s AND closed_at IS NULL RETURNING id" in closing[0]


@pytest.mark.asyncio
async def test_the_snapshot_is_bound_as_jsonb_and_survives_as_plain_json(pool, store, bot, config):
    """A bare ``dict`` raises inside psycopg and the write silently never happens."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    assert (await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id)).success

    bound = store.transcript_params[0]
    assert type(bound).__name__ == "Jsonb", "the transcript must be bound as psycopg's Jsonb"
    record = store.tickets[ticket_id]["transcript"]
    assert record["ticket"]["id"] == ticket_id
    assert record["messages"], "the record must carry the thread"
    json.dumps(record)                       # every value is JSON-safe: a datetime would raise


@pytest.mark.asyncio
async def test_the_transcript_assembler_converts_a_timestamp_to_iso_text():
    """The one conversion a jsonb bind needs: a datetime is not serialisable, its ISO text is."""
    import datetime

    converted = transcript._jsonable({"at": datetime.datetime(2026, 1, 2, 3, 4, 5),
                                      "n": 3, "name": "x"})
    assert converted == {"at": "2026-01-02T03:04:05", "n": 3, "name": "x"}
    json.dumps(converted)


# ------------------------------------------------------------------------------- 4. the scope

@pytest.mark.asyncio
async def test_a_manager_of_one_queue_cannot_read_another_queues_ticket(pool, store, bot, config):
    """The refusal is the SAME sentence a missing id earns, so ids cannot be enumerated."""
    ticket_id = await open_one(pool, bot, scope_token="Host B", subject="someone else",
                               ctx=reporter(pool, scope=Scope.restricted(("Host B",)),
                                            subject="someone else"))

    outsider = reporter(pool, scope=Scope.restricted(("Host A",)))
    refused = await ticket_actions.get_ticket(outsider, ticket_id=ticket_id)
    assert refused.success is False
    assert refused.message == policy.TICKET_NOT_FOUND

    missing = await ticket_actions.get_ticket(outsider, ticket_id=9999)
    assert missing.message == refused.message, "a refusal must not name the difference"


@pytest.mark.asyncio
async def test_a_forged_scope_token_is_refused_by_open_ticket(pool, store, bot, config, monkeypatch):
    """A crafted REST call must not be able to mint a queue."""
    monkeypatch.setattr(policy, "known_scope_tokens", lambda: {"Host A"})
    caller = reporter(pool)

    refused = await ticket_actions.open_ticket(caller, ticket_type="bug", subject="s",
                                               body="b", scope_token="Host Z")
    assert refused.success is False
    assert "Host Z" in refused.message
    assert not store.tickets, "a refused open must not write a row"


@pytest.mark.asyncio
async def test_open_ticket_accepts_a_declared_token(pool, store, bot, config, monkeypatch):
    monkeypatch.setattr(policy, "known_scope_tokens", lambda: {"Host A"})
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    assert store.tickets[ticket_id]["scope_token"] == "Host A"


@pytest.mark.asyncio
async def test_the_inbox_of_a_manager_lists_only_their_own_queue(pool, store, bot, config):
    await open_one(pool, bot, scope_token="Host A")
    await open_one(pool, bot, scope_token="Host B",
                   ctx=reporter(pool, scope=Scope.restricted(("Host B",)), subject="other"))

    host_a = make_ctx(pool, roles=("Host A",), subject="host-a-admin",
                      scope=Scope.cluster(("Host A",)))
    inbox = await ticket_actions.list_tickets(host_a)
    assert inbox.success
    assert [row["scope_token"] for row in inbox.data["tickets"]] == ["Host A"]


# ------------------------------------------- 5. staff is the PERSON, never the page it is browsing

@pytest.mark.asyncio
async def test_a_site_binding_is_never_staff_and_earns_the_missing_ticket_sentence(pool, store, bot,
                                                                                 config):
    """A page's binding names whose QUEUE it serves; it must never make its visitor staff of it.

    The scope is the site's own ``group_role`` value, which a real ``managed_by`` names — the exact
    shape that would otherwise read as "manager of that queue" and hand over the hidden notes.
    """
    theirs = await open_one(pool, bot, scope_token="Host A", subject="someone else",
                            ctx=reporter(pool, subject="someone else"))
    visitor = make_ctx(pool, subject="visitor", roles=(), scope=policy.site_scope("Host A"))

    assert policy.is_staff(visitor) is False
    refused = await ticket_actions.get_ticket(visitor, ticket_id=theirs)
    assert refused.success is False
    assert refused.message == policy.TICKET_NOT_FOUND
    missing = await ticket_actions.get_ticket(visitor, ticket_id=9999)
    assert missing.message == refused.message, "a refusal must not name the difference"

    note = await ticket_actions.post_ticket_reply(visitor, ticket_id=theirs, body="a note",
                                                  hidden=True)
    assert note.success is False
    assert note.message == policy.TICKET_NOT_FOUND
    close = await ticket_actions.close_ticket(visitor, ticket_id=theirs)
    assert close.success is False
    assert close.message == policy.TICKET_NOT_FOUND

    # the binding still FILTERS: a queue is not a licence
    assert policy.visible_tokens(policy.scope_of(visitor),
                                 ["Host A", "Host B", None]) == frozenset({"Host A"})


@pytest.mark.asyncio
async def test_the_console_manager_of_that_same_token_is_staff(pool, store, bot, config):
    """The scope the console resolves from the CALLER's grants keeps every manager's authority."""
    theirs = await open_one(pool, bot, scope_token="Host A", subject="someone else",
                            ctx=reporter(pool, subject="someone else"))

    manager = make_ctx(pool, roles=("Host A",), subject="host-a-admin",
                       scope=Scope.restricted(("Host A",)))
    assert policy.is_staff(manager) is True
    allowed = await ticket_actions.get_ticket(manager, ticket_id=theirs)
    assert allowed.success, allowed.message
    assert (await ticket_actions.close_ticket(manager, ticket_id=theirs)).success

    declared = make_ctx(pool, subject="a-local-account", roles=(),
                        scope=Scope.restricted(("Host A",), declared=True))
    assert policy.is_staff(declared) is True, "a local account's declaration IS its own scope"


@pytest.mark.asyncio
async def test_the_pages_identity_only_context_still_reads_the_reporters_own_ticket(pool, store,
                                                                                   bot, config):
    """The site page's context: the caller's identity, no scope and no roles.

    Scope decides who READS; that page reads nothing but the caller's own rows, so it must still
    resolve them while ``is_staff`` stays false — the identity is what admits a reporter, never a
    binding.
    """
    mine = await open_one(pool, bot, scope_token="Host A", ctx=reporter(pool, subject="me"))
    page = make_ctx(pool, subject="me", roles=(), scope=None)

    assert policy.is_staff(page) is False
    read = await ticket_actions.get_ticket(page, ticket_id=mine)
    assert read.success, read.message
    assert not any(row["hidden"] for row in read.data["messages"])
    foreign = await ticket_actions.get_ticket(page, ticket_id=9999)
    assert foreign.message == policy.TICKET_NOT_FOUND


# --------------------------------------------- 6. the door a message came through, as the row records it

@pytest.mark.asyncio
async def test_a_discord_filed_ticket_records_the_discord_door(pool, store, bot, config):
    """The modal's ticket is filed BY DISCORD: the opening message must not say "this website"."""
    ticket_id = await open_one(pool, bot,
                               ctx=make_ctx(pool, transport=TRANSPORT_DISCORD, backend="discord",
                                            subject="4711"))

    opening = [row for row in store.messages if row["ticket_id"] == ticket_id]
    assert len(opening) == 1
    assert opening[0]["source"] == "discord", "a Discord ticket must record the Discord door"


@pytest.mark.asyncio
async def test_a_site_filed_ticket_records_the_website_door(pool, store, bot, config):
    """The site's own context states no scope, and that is what makes it the website."""
    ticket_id = await open_one(pool, bot, ctx=site(pool))

    opening = [row for row in store.messages if row["ticket_id"] == ticket_id]
    assert opening[0]["source"] == "web"


@pytest.mark.asyncio
async def test_a_console_reply_and_a_site_reply_are_different_rows(pool, store, bot, config):
    """Three doors, ONE mapping: a console reply is not labelled a site reply in the stored rows."""
    ticket_id = await open_one(pool, bot, ctx=site(pool, subject="visitor"))

    console = await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id,
                                                     body="from the console")
    assert console.success, console.message
    visitor = await ticket_actions.post_ticket_reply(site(pool, subject="visitor"),
                                                     ticket_id=ticket_id, body="from the site")
    assert visitor.success, visitor.message

    doors = [(row["body"], row["source"]) for row in store.messages if row["ticket_id"] == ticket_id]
    assert ("from the console", "console") in doors, doors
    assert ("from the site", "web") in doors, doors
    assert len({source for _body, source in doors}) == 2, doors


# ------------------------------------------- 6b. the server a ticket is about, as the row records it


@pytest.mark.asyncio
async def test_a_discord_filed_ticket_carries_the_server_the_modal_chose(pool, store, bot, config):
    """The modal's chosen server is stored on the ticket, and a read answers it back."""
    ctx = make_ctx(pool, transport=TRANSPORT_DISCORD, backend="discord", subject="4711")
    opened = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="SRS-1",
                                              body="It dies at 60%.", server_name="SRS-1")
    assert opened.success, opened.message

    read = await ticket_actions.get_ticket(ctx, ticket_id=int(opened.data["ticket_id"]))
    assert read.success, read.message
    assert read.data["ticket"]["server_name"] == "SRS-1"


@pytest.mark.asyncio
async def test_a_site_filed_ticket_without_a_server_stores_null(pool, store, bot, config):
    """The site's server field can be empty: an empty answer is NULL on the row, never an empty string."""
    ctx = site(pool, subject="visitor")
    opened = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="SRS-1",
                                              body="It dies at 60%.", server_name="")
    assert opened.success, opened.message

    read = await ticket_actions.get_ticket(ctx, ticket_id=int(opened.data["ticket_id"]))
    assert read.success, read.message
    assert read.data["ticket"]["server_name"] is None


# ------------------------------------------------- 7. the close reason is bounded, and writes nothing

@pytest.mark.asyncio
async def test_an_over_long_resolution_is_a_typed_refusal_and_writes_nothing(pool, store, bot, config):
    """``resolution`` reaches the row AND the frozen record, so it carries the body's bound."""
    ticket_id = await open_one(pool, bot, ctx=site(pool))
    store.statements.clear()

    refused = await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id,
                                                resolution="x" * 4001)

    assert refused.success is False
    assert refused.message == ticket_actions.RESOLUTION_TOO_LONG.format(4000)
    assert store.tickets[ticket_id]["closed_at"] is None, "a refused close must not close"
    assert store.transcript_params == [], "a refused close must not freeze a snapshot"
    assert store.statements == [], "a refused close must not touch the database at all"


@pytest.mark.asyncio
async def test_a_resolution_at_the_bound_is_still_accepted(pool, store, bot, config):
    """The bound is a maximum, not a warning: exactly ``limits.body`` characters close the ticket."""
    ticket_id = await open_one(pool, bot, ctx=site(pool))
    reason = "y" * 4000

    closed = await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id, resolution=reason)
    assert closed.success, closed.message
    assert store.tickets[ticket_id]["resolution"] == reason


# ---------------------------------- 8. "mine" needs an identity, and says so instead of answering []

@pytest.mark.asyncio
async def test_mine_with_no_identity_is_the_signed_in_refusal_not_an_empty_list(pool, store, bot,
                                                                              config):
    """REST and MCP can reach this state; an empty success would read as "you have no tickets"."""
    anonymous = ActionContext(node=_Node(), bus=_Bus())
    anonymous._transport = TRANSPORT_WEB
    anonymous._db_pool = pool

    refused = await ticket_actions.list_tickets(anonymous, mine=True)

    assert refused.success is False
    assert refused.message == ticket_actions.SIGNED_IN_ONLY
    assert refused.data.get("tickets") is None, "a refusal must not answer a (empty) list"


# ------------------------------------------------------------------------ 9. the type list

@pytest.mark.asyncio
async def test_ticket_types_answers_an_empty_list_with_a_warning_when_unusable(monkeypatch, caplog):
    monkeypatch.setattr(types, "plugin_config",
                        lambda: {"types": [{"id": "bug", "label": ""}]})
    with caplog.at_level("WARNING", logger="plugins.tickets.types"):
        result = await ticket_actions.ticket_types(make_ctx(_Pool(_Store())))

    assert result.success is True, "a render must not turn a broken config into an error"
    assert result.data["types"] == []
    assert any(record.levelname == "WARNING" for record in caplog.records)


@pytest.mark.asyncio
async def test_ticket_types_answers_the_shipped_list_when_the_config_names_none(monkeypatch):
    monkeypatch.setattr(types, "plugin_config", lambda: {})
    result = await ticket_actions.ticket_types(make_ctx(_Pool(_Store())))
    assert [entry["id"] for entry in result.data["types"]] == ["bug", "ban", "other"]


# ------------------------------------------------------------------- the seam: transport + audit

@pytest.mark.asyncio
async def test_every_write_reports_a_recorded_audit(pool, store, bot, config, monkeypatch):
    from core.actions import AUDIT_RECORDED

    monkeypatch.setattr(policy, "known_scope_tokens", lambda: {"Host A"})
    opened = await ticket_actions.open_ticket(reporter(pool), ticket_type="bug", subject="s",
                                              body="b", scope_token="Host A")
    assert opened.data["audit"] == AUDIT_RECORDED
    replied = await ticket_actions.post_ticket_reply(staff(pool), ticket_id=opened.data["ticket_id"],
                                                     body="hello")
    assert replied.data["audit"] == AUDIT_RECORDED
    closed = await ticket_actions.close_ticket(staff(pool), ticket_id=opened.data["ticket_id"])
    assert closed.data["audit"] == AUDIT_RECORDED
    assert len(bot.entries) == 3


@pytest.mark.parametrize("transport", [TRANSPORT_PLUGIN, TRANSPORT_SERVICE])
@pytest.mark.asyncio
async def test_open_ticket_refuses_a_caller_with_no_person_behind_it(pool, store, bot, config,
                                                                   monkeypatch, transport):
    monkeypatch.setattr(policy, "known_scope_tokens", lambda: {"Host A"})
    result = await ticket_actions.open_ticket(make_ctx(pool, transport=transport),
                                              ticket_type="bug", subject="s", body="b")
    assert result.success is False
    assert result.message == ticket_actions.PEOPLE_ONLY
    assert not store.tickets


@pytest.mark.asyncio
async def test_a_discord_caller_is_admitted(pool, store, bot, config, monkeypatch):
    """The cog's writes take the same path as a web caller's — the split is person/not-person."""
    monkeypatch.setattr(policy, "known_scope_tokens", lambda: set())
    result = await ticket_actions.open_ticket(make_ctx(pool, transport=TRANSPORT_DISCORD),
                                              ticket_type="bug", subject="s", body="b")
    assert result.success, result.message


# ------------------------------------------------------------------------------- the gate

# ------------------------------------------------- 10. accepted: the first staff message in scope

def discord_staff(pool) -> ActionContext:
    """A staff member whose door IS Discord — the channel reply and the mirror's caller."""
    return make_ctx(pool, transport=TRANSPORT_DISCORD, backend="discord", subject="4711",
                    roles=("DCS Admin",), scope=Scope.cluster(("Host A",)), display="Mod Mia")


@pytest.mark.asyncio
async def test_the_first_staff_reply_accepts_the_ticket_and_stamps_the_actor(pool, store, bot,
                                                                            config):
    """A staff answer IS the acceptance: the ticket moves ``open`` -> ``accepted`` on that write."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")

    reply = await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id, body="on it")

    assert reply.success, reply.message
    row = store.tickets[ticket_id]
    assert row["status"] == "accepted"
    assert row["accepted_by"] == "Special K", "the actor's NAME is snapshotted on the row"
    assert row["accepted_at"], "the accept must be stamped"


@pytest.mark.asyncio
async def test_a_discord_reply_accepts_the_same_way_as_a_console_one(pool, store, bot, config):
    """Three doors, ONE rule: the door a message came through changes nothing about the accept."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")

    reply = await ticket_actions.post_ticket_reply(discord_staff(pool), ticket_id=ticket_id,
                                                   body="looking into it")
    assert reply.success, reply.message
    row = store.tickets[ticket_id]
    assert row["status"] == "accepted"
    assert row["accepted_by"] == "Mod Mia"
    doors = [(entry["body"], entry["source"]) for entry in store.messages
             if entry["ticket_id"] == ticket_id]
    assert ("looking into it", "discord") in doors, doors


class _Member:
    """A guild member as the channel mirror reads one."""

    def __init__(self, snowflake: int, name: str, roles=()):
        self.id = snowflake
        self.display_name = name
        self.name = name
        self.bot = False
        self.roles = [_Role(role) for role in roles]


class _Role:
    def __init__(self, name: str):
        self.name = name


class _ChannelMessage:
    """One message typed in a ticket channel."""

    def __init__(self, author, body: str, message_id: int, channel_id: int = 100):
        self.author = author
        self.content = body
        self.id = message_id
        self.channel = type("Channel", (), {"id": channel_id})()


@pytest.mark.asyncio
async def test_a_staff_message_typed_in_the_channel_accepts_it(pool, store, bot, config):
    """The mirror is the third door: a staff answer in the CHANNEL is an answer too."""
    from plugins.tickets import views

    ticket_id = await open_one(pool, bot, scope_token="Host A")
    # a cluster role is NARROWED by managed_by: a DCS Admin without the queue's own role is not
    # staff of that queue, which is the same rule the console applies to a manager's scope
    author = _Member(4711, "Mod Mia", roles=("DCS Admin", "Host A"))
    ctx = views.member_context(author, pool=pool)
    message = _ChannelMessage(author, "on it", 900)

    written = await views.mirror_message(pool, store.tickets[ticket_id], message, ctx)

    assert written is True
    row = store.tickets[ticket_id]
    assert row["status"] == "accepted"
    assert row["accepted_by"] == "Mod Mia"


@pytest.mark.asyncio
async def test_a_reporters_channel_message_never_accepts(pool, store, bot, config):
    """The negative on the mirror path: only staff work takes a ticket out of ``open``."""
    from plugins.tickets import views

    ticket_id = await open_one(pool, bot, scope_token="Host A",
                               ctx=reporter(pool, subject="4711"))
    author = _Member(4711, "Reporter Rob", roles=("Reporter",))
    ctx = views.member_context(author, pool=pool)
    message = _ChannelMessage(author, "any news?", 901)

    written = await views.mirror_message(pool, store.tickets[ticket_id], message, ctx)

    assert written is True
    assert store.tickets[ticket_id]["status"] == "open"


@pytest.mark.asyncio
async def test_a_hidden_staff_note_accepts_too(pool, store, bot, config):
    """A note is a staff answer nobody but the staff sees — it is still staff work starting."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")

    note = await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id,
                                                  body="internal note", hidden=True)
    assert note.success, note.message
    assert store.tickets[ticket_id]["status"] == "accepted"


@pytest.mark.asyncio
async def test_the_reporters_own_message_never_accepts(pool, store, bot, config):
    """The reporter asking for an update is not the ticket being accepted."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    reporter_ctx = make_ctx(pool, subject="reporter", scope=Scope.restricted(("Reporter",)))

    reply = await ticket_actions.post_ticket_reply(reporter_ctx, ticket_id=ticket_id,
                                                   body="any news?")
    assert reply.success, reply.message
    row = store.tickets[ticket_id]
    assert row["status"] == "open", "a reporter's message must not accept their own ticket"
    assert row["accepted_at"] is None and row["accepted_by"] is None


@pytest.mark.asyncio
async def test_a_second_staff_message_does_not_move_the_accept_stamp(pool, store, bot, config):
    """``accepted_by`` is WHO accepted it, so a later answer must not overwrite it.

    The accept is a CONDITIONAL statement (``AND status = %s AND closed_at IS NULL``), which is why
    a double that only rewrites the row could not show this: the count of accept statements can.
    """
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    assert (await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id,
                                                   body="first")).success
    stamped = dict(store.tickets[ticket_id])

    assert (await ticket_actions.post_ticket_reply(discord_staff(pool), ticket_id=ticket_id,
                                                   body="second")).success

    row = store.tickets[ticket_id]
    assert row["status"] == "accepted"
    assert (row["accepted_at"], row["accepted_by"]) == (stamped["accepted_at"],
                                                        stamped["accepted_by"])
    accepting = [statement for statement in store.statements
                 if statement.startswith("UPDATE") and "accepted_at" in statement]
    assert len(accepting) == 2, "each message states the conditional accept; only one may match"


@pytest.mark.asyncio
async def test_a_closed_ticket_is_never_accepted(pool, store, bot, config):
    """Close is the end of the state machine: a reply to a closed ticket is refused, not accepted."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    assert (await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id)).success

    refused = await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id, body="psst")

    assert refused.success is False
    assert refused.message == ticket_actions.ALREADY_CLOSED.format(ticket_id)
    row = store.tickets[ticket_id]
    assert row["status"] == "closed" and row["accepted_at"] is None


@pytest.mark.asyncio
async def test_a_closed_ticket_that_was_accepted_keeps_the_actor_in_its_transcript(pool, store,
                                                                                   bot, config):
    """A closed conversation says who took it: the frozen record carries ``accepted_by``."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    assert (await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id,
                                                   body="on it")).success
    assert (await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id,
                                              resolution="done")).success

    record = store.tickets[ticket_id]["transcript"]

    assert record["ticket"]["accepted_by"] == "Special K"
    assert record["ticket"]["accepted_at"] == "2026-01-01T00:30:00"


# ------------------------------------------------------- 11. the state a read accepts, and the badge

@pytest.mark.asyncio
async def test_every_read_accepts_the_accepted_status(pool, store, bot, config):
    """``accepted`` is a status of its own: a filter that knows only two of three is a bug."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    assert (await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id,
                                                   body="on it")).success

    listed = await ticket_actions.list_tickets(staff(pool), status="accepted")
    assert listed.success, listed.message
    assert [row["id"] for row in listed.data["tickets"]] == [ticket_id]

    unknown = await ticket_actions.list_tickets(staff(pool), status="pending")
    assert unknown.success is False
    assert unknown.message == ticket_actions.UNKNOWN_STATUS.format("pending")


@pytest.mark.asyncio
async def test_an_accepted_ticket_still_reaches_the_unread_badge(pool, store, bot, config):
    """Accepting must not silence the badge: the answer that follows the accept is the signal."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    assert (await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id,
                                                   body="on it")).success
    assert store.tickets[ticket_id]["status"] == "accepted"
    assert (await ticket_actions.post_ticket_reply(
        make_ctx(pool, subject="reporter", scope=Scope.restricted(("Reporter",))),
        ticket_id=ticket_id, body="thanks, any news?")).success

    badge = await ticket_actions.ticket_unread(staff(pool))

    assert badge.success, badge.message
    assert [row["id"] for row in badge.data["tickets"]] == [ticket_id]


@pytest.mark.asyncio
async def test_a_closed_ticket_never_reaches_the_unread_badge(pool, store, bot, config):
    """The control: the badge is for work in flight, and a closed ticket is not."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    assert (await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id)).success
    store.messages.append({                        # a message that would otherwise count
        "id": 999, "ticket_id": ticket_id, "author_key": "local:reporter",
        "author_name": "Someone", "author_kind": "reporter", "hidden": False,
        "body": "hello?", "source": "web", "discord_message_id": None,
        "created_at": "2026-01-03T00:00:00"})

    badge = await ticket_actions.ticket_unread(staff(pool))

    assert badge.success, badge.message
    assert badge.data["tickets"] == []


# --------------------------------------------------------------- 12. files, through the actions

@pytest.mark.asyncio
async def test_a_file_attached_to_a_new_ticket_is_a_row_and_a_file(pool, store, bot, config,
                                                                  store_root):
    """``open_ticket`` takes uploads and attaches them to the OPENING message."""
    result = await ticket_actions.open_ticket(
        reporter(pool, scope=Scope.restricted(("Host A",))), ticket_type="bug", subject="ACMI",
        body="see the file", scope_token="Host A",
        uploads=[upload("track.acmi", b"acmi-bytes")])

    assert result.success, result.message
    ticket_id = int(result.data["ticket_id"])
    opening = [row for row in store.messages if row["ticket_id"] == ticket_id][0]
    assert len(store.attachments) == 1
    stored = store.attachments[0]
    assert stored["message_id"] == opening["id"], "the file belongs to the opening message"
    assert stored["filename"] == "track.acmi", "the ORIGINAL name is the download name"
    assert stored["size_bytes"] == len(b"acmi-bytes")
    assert stored["wiped_at"] is None
    assert (store_root / str(ticket_id) / stored["stored_name"]).read_bytes() == b"acmi-bytes"


@pytest.mark.asyncio
async def test_a_reply_takes_its_own_files(pool, store, bot, config, store_root):
    ticket_id = await open_one(pool, bot, scope_token="Host A")

    reply = await ticket_actions.post_ticket_reply(
        staff(pool), ticket_id=ticket_id, body="logs attached",
        uploads=[upload("server.log", b"log line"), upload("screen.png", b"png")])

    assert reply.success, reply.message
    files_here = [row for row in store.attachments if row["ticket_id"] == ticket_id]
    assert [row["filename"] for row in files_here] == ["server.log", "screen.png"]
    reply_message = [row for row in store.messages
                     if row["ticket_id"] == ticket_id and row["body"] == "logs attached"][0]
    assert {row["message_id"] for row in files_here} == {reply_message["id"]}
    for row in files_here:
        assert (store_root / str(ticket_id) / row["stored_name"]).exists()


@pytest.mark.asyncio
async def test_a_refused_file_takes_the_whole_open_down(pool, store, bot, config, store_root):
    """NEVER a ticket whose attachment was silently dropped: the refusal names the file."""
    refused = await ticket_actions.open_ticket(
        reporter(pool), ticket_type="bug", subject="s", body="b",
        uploads=[upload("payload.exe", b"MZ")])

    assert refused.success is False
    assert refused.message == files.UNKNOWN_SUFFIX.format("payload.exe", files.SUFFIX_LIST)
    assert store.tickets == {}, "a refused file must not leave a ticket behind"
    assert store.attachments == []
    assert store.statements == [], "nothing may reach the database at all"
    assert not store_root.exists() or not any(store_root.iterdir())


@pytest.mark.asyncio
async def test_a_refused_file_takes_the_whole_reply_down(pool, store, bot, config, store_root):
    """The same rule on a reply: the message is not written either."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    before = len(store.messages)

    refused = await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id,
                                                     body="look", uploads=[upload("../x.zip")])

    assert refused.success is False
    assert refused.message == files.NAME_IS_A_PATH.format("../x.zip")
    assert len(store.messages) == before, "the refused reply must not be recorded"
    assert store.attachments == []


@pytest.mark.asyncio
async def test_ten_files_are_taken_and_an_eleventh_is_refused(pool, store, bot, config):
    """The cap is per TICKET, not per call: the eleventh file of a thread is the one refused."""
    ten = [upload(f"shot{index}.png", b"x") for index in range(10)]
    opened = await ticket_actions.open_ticket(reporter(pool), ticket_type="bug", subject="s",
                                              body="b", uploads=ten)
    assert opened.success, opened.message
    assert len(store.attachments) == 10

    eleventh = await ticket_actions.post_ticket_reply(staff(pool), ticket_id=opened.data["ticket_id"],
                                                      body="one more",
                                                      uploads=[upload("last.png", b"x")])

    assert eleventh.success is False
    assert eleventh.message == files.TOO_MANY.format(10)
    assert len(store.attachments) == 10


@pytest.mark.asyncio
async def test_closing_wipes_the_files_and_the_transcript_keeps_their_names(pool, store, bot, config,
                                                                           store_root):
    """Close deletes the bytes, stamps the row, and the frozen record still says what was there."""
    opened = await ticket_actions.open_ticket(
        reporter(pool), ticket_type="bug", subject="ACMI", body="see file",
        uploads=[upload("track.acmi", b"acmi-bytes")])
    ticket_id = int(opened.data["ticket_id"])
    path = store_root / str(ticket_id) / store.attachments[0]["stored_name"]
    assert path.exists()

    closed = await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id, resolution="done")

    assert closed.success, closed.message
    assert not path.exists(), "the file must be gone once the ticket is closed"
    assert store.attachments[0]["wiped_at"], "the row must say when it was wiped"
    record = store.tickets[ticket_id]["transcript"]
    assert record["messages"][0]["attachments"] == [
        {"filename": "track.acmi", "size_bytes": len(b"acmi-bytes"), "wiped": True}]


@pytest.mark.asyncio
async def test_a_close_survives_a_file_that_is_already_gone(pool, store, bot, config, store_root,
                                                            caplog):
    """A tidy-up by hand must not turn a close into a failure: the row is what the close is about."""
    opened = await ticket_actions.open_ticket(
        reporter(pool), ticket_type="bug", subject="s", body="b",
        uploads=[upload("track.acmi", b"acmi-bytes")])
    ticket_id = int(opened.data["ticket_id"])
    (store_root / str(ticket_id) / store.attachments[0]["stored_name"]).unlink()

    with caplog.at_level("DEBUG", logger="plugins.tickets.files"):
        closed = await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id)

    assert closed.success, closed.message
    assert store.tickets[ticket_id]["closed_at"] is not None


@pytest.mark.asyncio
async def test_the_transcript_carries_each_messages_files(pool, store, bot, config):
    """Both surfaces render from this payload, so the shape is stated here: name, size, wiped."""
    opened = await ticket_actions.open_ticket(
        reporter(pool), ticket_type="bug", subject="s", body="b",
        uploads=[upload("track.acmi", b"acmi-bytes")])
    ticket_id = int(opened.data["ticket_id"])

    live = await ticket_actions.ticket_transcript(reporter(pool), ticket_id=ticket_id)

    assert live.success, live.message
    assert live.data["messages"][0]["attachments"] == [
        {"filename": "track.acmi", "size_bytes": len(b"acmi-bytes"), "wiped": False}]


@pytest.mark.asyncio
async def test_a_record_frozen_before_files_existed_still_renders(pool, store, bot, config):
    """A transcript closed by the previous version has no attachment key: a render must not fail."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    store.tickets[ticket_id]["closed_at"] = "2026-01-02T00:00:00"
    store.tickets[ticket_id]["status"] = "closed"
    store.tickets[ticket_id]["transcript"] = {
        "ticket": {"id": ticket_id, "reporter_key": "local:reporter", "status": "closed"},
        "messages": [{"id": 1, "ticket_id": ticket_id, "author_key": "local:reporter",
                      "hidden": False, "body": "old words"}]}

    read = await ticket_actions.ticket_transcript(staff(pool), ticket_id=ticket_id)

    assert read.success, read.message
    assert read.data["messages"][0]["attachments"] == []
    assert read.data["messages"][0]["body"] == "old words"


@pytest.mark.asyncio
async def test_a_reporter_never_sees_the_files_of_a_hidden_note(pool, store, bot, config):
    """A note's attachment is part of the note: hidden with it, never rendered to a reporter."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    assert (await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id, body="note",
                                                   hidden=True,
                                                   uploads=[upload("internal.log", b"x")])).success

    mine = await ticket_actions.get_ticket(reporter(pool), ticket_id=ticket_id)

    assert mine.success
    assert not any(row["hidden"] for row in mine.data["messages"])
    assert all(not row["attachments"] for row in mine.data["messages"])
    theirs = await ticket_actions.get_ticket(staff(pool), ticket_id=ticket_id)
    hidden_row = [row for row in theirs.data["messages"] if row["hidden"]][0]
    assert hidden_row["attachments"] == [
        {"filename": "internal.log", "size_bytes": 1, "wiped": False}]


@pytest.mark.asyncio
async def test_a_ticket_with_no_uploads_is_unchanged(pool, store, bot, config, store_root):
    """The control pin: every ticket filed before today keeps behaving exactly as it did."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    assert (await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id,
                                                   body="hello")).success
    assert (await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id)).success

    assert store.attachments == []
    assert not store_root.exists(), "no file was uploaded, so no folder was created"
    record = store.tickets[ticket_id]["transcript"]
    assert all(message["attachments"] == [] for message in record["messages"])
    assert record["ticket"]["status"] == "closed"


# ------------------------------------------------------------------ 13. the reporter's linked player

@pytest.mark.asyncio
async def test_the_reporters_ucid_is_filled_when_discord_id_resolves_to_a_player(pool, store, bot,
                                                                                config):
    """``reporter_ucid`` is a snapshot of the LINK, read from the roster the bot already keeps."""
    store.players[4711] = "abc123def"

    ticket_id = await open_one(pool, bot, ctx=discord_staff(pool))

    assert store.tickets[ticket_id]["reporter_ucid"] == "abc123def"
    assert store.tickets[ticket_id]["reporter_discord_id"] == 4711


@pytest.mark.asyncio
async def test_an_unresolved_reporter_ucid_stays_null_and_never_refuses(pool, store, bot, config):
    """Best effort: a reporter nobody linked is still a reporter."""
    ticket_id = await open_one(pool, bot, ctx=discord_staff(pool))

    assert store.tickets[ticket_id]["reporter_ucid"] is None
    assert store.tickets[ticket_id]["status"] == "open"


@pytest.mark.asyncio
async def test_a_web_reporter_has_no_ucid_to_resolve(pool, store, bot, config):
    """No Discord id, no lookup: a site visitor's row keeps the NULL it was filed with."""
    ticket_id = await open_one(pool, bot, ctx=site(pool))

    assert store.tickets[ticket_id]["reporter_ucid"] is None
    assert not [row for row in store.statements if "FROM players" in row]


def test_the_discord_bridge_is_none_per_config_shape():
    """``None`` is OFF: an absent cog, an absent block and an explicit false all stand down."""

    class Cog:
        def __init__(self, config):
            self._config = config

        def get_config(self, server=None):
            return self._config

    assert gate.discord_bridge(cog=None) is None
    assert gate.discord_bridge(Cog({})) is None
    assert gate.discord_bridge(Cog({"discord": {}})) is None
    assert gate.discord_bridge(Cog({"discord": {"enabled": False}})) is None
    only_true = Cog({"discord": {"enabled": True}})
    assert gate.discord_bridge(only_true) is only_true


def test_every_call_site_tolerates_an_absent_bridge():
    """The shipped default is Discord OFF, so a call site must survive ``None``."""
    assert gate.bridge_method(None, "open_channel") is None
    assert gate.bridge_method(object(), "open_channel") is None


# -------------------------------------------- the per-ticket cap is decided under a ROW LOCK

def _lock_statements(store) -> list[int]:
    """The positions of the ticket row locks one call issued."""
    return [index for index, statement in enumerate(store.statements)
            if "FOR UPDATE" in statement.upper()]


@pytest.mark.asyncio
async def test_the_per_ticket_cap_is_counted_under_the_tickets_row_lock(pool, store, bot, config):
    """The cap's ``COUNT`` is preceded by ``SELECT … FOR UPDATE`` on the SAME ticket.

    THE DOUBLE CANNOT SHOW CONCURRENCY: one process serialises its own calls, so a green run here is
    NOT evidence that two replies cannot both pass. What it does show is the STATEMENT — the lock
    that makes a second transaction wait for the first to commit — and its ORDER, which is the whole
    of the guarantee: a count taken before the lock, or a lock taken after it, protects nothing.
    A live PostgreSQL is what would have to show the two transactions actually serialising.
    """
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    store.statements.clear()

    reply = await ticket_actions.post_ticket_reply(
        staff(pool), ticket_id=ticket_id, body="one file", uploads=[upload("shot.png", b"x")])

    assert reply.success, reply.message
    locks = _lock_statements(store)
    counts = [index for index, statement in enumerate(store.statements)
              if statement.startswith("SELECT COUNT(*) AS count FROM tk_ticket_attachments")]
    assert locks, "the per-ticket cap is decided against an unlocked count"
    assert "FROM tk_tickets WHERE id = %s FOR UPDATE" in store.statements[locks[-1]], \
        "the lock is not the ticket's own row"
    assert counts and counts[-1] > locks[-1], \
        "the count must come AFTER the lock, on the same transaction"


@pytest.mark.asyncio
async def test_a_reply_without_files_takes_the_row_lock_too(pool, store, bot, config):
    """A text-only reply is serialised as well: the SEQUENCE, not the cap, is what it pays for.

    The lock is not the cap's private tool any more — it is what makes "is this ticket still open?"
    a decision instead of a race, and a message is exactly as unwanted on a closed ticket as a file
    is. So every reply takes it, and the price is one ``SELECT … FOR UPDATE`` on the ticket's row.
    """
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    store.statements.clear()

    reply = await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id, body="no files")

    assert reply.success, reply.message
    locks = _lock_statements(store)
    assert len(locks) == 1, f"a fileless reply took {len(locks)} row locks, expected one"
    assert "closed_at" in store.statements[locks[0]], \
        "the locked row does not carry the state the reply reads"


@pytest.mark.asyncio
async def test_a_reply_that_waits_for_a_close_is_refused_and_leaves_no_file(
        pool, store, bot, config, store_root):
    """THE CLOSE WINS: a reply that takes the lock after a close committed is refused, no row, no file.

    THE DOUBLE SERIALISES ITS OWN CALLS, so this is NOT concurrency: ``_Store.on_lock`` fires while
    the reply's ``SELECT … FOR UPDATE`` is being answered and runs the close's own statements first,
    which is what a real wait on that row hands back — the row as the other transaction committed it.
    The pin grades the LOCK and the REFUSAL, and that nothing of the refused reply survives.
    """
    ticket_id = await open_one(pool, bot, scope_token="Host A")

    def close_behind_the_lock(state) -> None:
        state.on_lock = None                     # one shot: only the waiting reply sees this
        assert state.close(ticket_id, ("closed", "staffer", "", ticket_id)) is not None
        state.wipe_attachments(ticket_id)

    store.on_lock = close_behind_the_lock
    store.statements.clear()

    reply = await ticket_actions.post_ticket_reply(
        staff(pool), ticket_id=ticket_id, body="one last file",
        uploads=[upload("shot.png", b"x")])

    assert not reply.success, "a reply that waited for a close still landed"
    assert reply.message == ticket_actions.ALREADY_CLOSED.format(ticket_id)
    assert store.attachments == [], "the refused reply left its attachment row behind"
    assert not (store_root / str(ticket_id)).exists(), "the refused reply left its bytes on disk"
    assert not [row for row in store.messages if row["body"] == "one last file"]
    locks = _lock_statements(store)
    assert locks, "the reply read the closed state without taking the row lock"
    writes = [index for index, statement in enumerate(store.statements)
              if statement.startswith(("INSERT INTO tk_ticket_messages",
                                       "INSERT INTO tk_ticket_attachments"))]
    assert all(index > locks[0] for index in writes), \
        "the reply wrote before it asked the locked row whether the ticket was open"


@pytest.mark.asyncio
async def test_an_ordinary_reply_to_an_open_ticket_still_lands_with_its_file(
        pool, store, bot, config, store_root):
    """The control: the lock adds a wait, not a behaviour — an open ticket takes the reply and file."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")

    reply = await ticket_actions.post_ticket_reply(
        staff(pool), ticket_id=ticket_id, body="logs attached",
        uploads=[upload("server.log", b"log-bytes")])

    assert reply.success, reply.message
    assert store.tickets[ticket_id]["closed_at"] is None
    rows = [row for row in store.attachments if row["ticket_id"] == ticket_id]
    assert [row["filename"] for row in rows] == ["server.log"]
    assert (store_root / str(ticket_id) / rows[0]["stored_name"]).read_bytes() == b"log-bytes"


# ------------------------------------ a transaction that does not commit leaves no file behind

@pytest.mark.asyncio
async def test_a_commit_that_fails_leaves_no_file_on_disk(pool, store, bot, config, store_root,
                                                          monkeypatch, caplog):
    """The commit is the connection's own exit: a failure THERE must not leave a rowless file.

    The double writes its rows eagerly, so it is not a transaction — what this pin states is the
    caller's own duty: the files ``_attach`` stored are unlinked when the block that surrounds it
    raises, and the DEBUG line says why.
    """
    async def failing_exit(self, *exc):
        raise RuntimeError("the commit failed")

    monkeypatch.setattr(_Connection, "__aexit__", failing_exit)

    with caplog.at_level("DEBUG", logger="plugins.tickets.actions"):
        opened = await ticket_actions.open_ticket(
            reporter(pool), ticket_type="bug", subject="s", body="b",
            uploads=[upload("track.acmi", b"acmi-bytes")])

    assert opened.success is False, "a failed commit reported the ticket as opened"
    assert opened.message == ticket_actions.DB_UNAVAILABLE
    assert store.attachments, "the double records the row eagerly; the FILE is what this pin is about"
    assert not (store_root / "1").exists() or list((store_root / "1").iterdir()) == [], \
        "a transaction that never committed left a file on disk"
    assert any(record.levelname == "DEBUG" for record in caplog.records), \
        "the cleanup is not reported at DEBUG"


# ------------------------- banned-only types: one declaration, one reader, one filtered offer
#
# A type may declare that it only makes sense for a BANNED player (``banned_only``). The offer then
# depends on the caller: a linked player is shown it only while their own ban is active, an UNLINKED
# reporter always is (nobody can tell whether they are banned, and an appeal must never be
# unreachable), and the console always is (it files on somebody's behalf). The ban state itself is
# the mission plugin's read, reached through the action seam — an installation without that plugin
# answers "cannot tell", which is fail-OPEN here, never "not banned".

#: A type list with one banned-only type beside a plain one.
BANNED_TYPES = {
    "types": [
        {"id": "bug", "label": "Bug report", "help": "Something is broken."},
        {"id": "unban", "label": "Unban request", "help": "Ask us to lift a ban.",
         "banned_only": True},
    ]
}

#: The refusal the desk answers a crafted request for a banned-only type with.
BANNED_ONLY = "This ticket type is only for a player who is banned on one of our servers, and you "\
              "are not banned."


@pytest.fixture
def banned_config(monkeypatch, tmp_path) -> dict:
    """The plugin config carrying the banned-only declaration, and a store this test owns."""
    resolved = {**BANNED_TYPES, "attachments": {"dir": str(tmp_path / "attachments")}}
    monkeypatch.setattr(types, "plugin_config", lambda: dict(resolved))
    return resolved


def ban_reader(monkeypatch, *, banned=None, answers=True, calls=None) -> None:
    """Stand in for the mission plugin's ``player_bans`` read, through the SAME seam.

    ``answers=False`` models an installation that does not load the mission plugin: the seam's own
    typed ``action_unavailable`` answer, which the desk must read as "cannot tell" and keep offering.
    """
    async def fake(qualname, ctx, **params):
        if calls is not None:
            calls.append((qualname, dict(params)))
        if not answers:
            return ActionResult(success=False,
                                message=f"Action '{qualname}' is not available in this installation.",
                                code="action_unavailable")
        return ActionResult(success=True, message="", data={"banned": banned, "bans": []})

    monkeypatch.setattr(ticket_actions, "read_action", fake)


def linked(pool, *, discord_id=4711) -> ActionContext:
    """A signed-in reporter whose door IS Discord — the identity a roster link can be read off."""
    return make_ctx(pool, backend="discord", subject=str(discord_id))


@pytest.mark.asyncio
async def test_the_shipped_list_with_no_config_offers_three_types_and_marks_the_unban_one(monkeypatch):
    """The DEFAULTS are the install: an installation with no ``tickets.yaml`` gets this desk."""
    monkeypatch.setattr(types, "plugin_config", lambda: {})
    result = await ticket_actions.ticket_types(make_ctx(_Pool(_Store())))

    entries = result.data["types"]
    assert [entry["id"] for entry in entries] == ["bug", "ban", "other"]
    marked = {entry["id"]: entry["banned_only"] for entry in entries}
    assert marked == {"bug": False, "ban": True, "other": False}
    labels = {entry["id"]: entry["label"] for entry in entries}
    assert labels["ban"] == "Unban request"
    assert labels["other"] == "Other"


@pytest.mark.asyncio
async def test_a_linked_unbanned_reporter_is_not_offered_the_shipped_unban_type(store, monkeypatch):
    monkeypatch.setattr(types, "plugin_config", lambda: {})
    store.players[4711] = "a" * 32
    ban_reader(monkeypatch, banned=False)
    result = await ticket_actions.ticket_types(make_ctx(_Pool(store), backend="discord",
                                                       subject="4711"))
    assert [entry["id"] for entry in result.data["types"]] == ["bug", "other"]


@pytest.mark.asyncio
async def test_ticket_types_offers_the_unban_type_to_a_linked_banned_reporter(pool, store,
                                                                             monkeypatch,
                                                                             banned_config):
    store.players[4711] = "a" * 32
    calls: list = []
    ban_reader(monkeypatch, banned=True, calls=calls)
    result = await ticket_actions.ticket_types(linked(pool))

    assert [entry["id"] for entry in result.data["types"]] == ["bug", "unban"]
    assert calls == [("player_bans", {"ucid": "a" * 32})], \
        "the ban state must be read for the ucid the roster links, through the action seam"


@pytest.mark.asyncio
async def test_ticket_types_drops_the_unban_type_for_a_linked_unbanned_reporter(pool, store,
                                                                               monkeypatch,
                                                                               banned_config):
    store.players[4711] = "a" * 32
    ban_reader(monkeypatch, banned=False)
    result = await ticket_actions.ticket_types(linked(pool))
    assert [entry["id"] for entry in result.data["types"]] == ["bug"]


@pytest.mark.asyncio
async def test_ticket_types_keeps_the_unban_label_when_it_withholds_the_type(pool, store,
                                                                          monkeypatch, banned_config):
    """The label map is COMPLETE while the picker is filtered, and ``withheld`` names the gap.

    A reporter who filed an appeal before it was withheld still reads it by NAME in their own list
    and thread, so the answer cannot derive its labels from the filtered list alone.
    """
    store.players[4711] = "a" * 32
    ban_reader(monkeypatch, banned=False)
    data = (await ticket_actions.ticket_types(linked(pool))).data

    assert [entry["id"] for entry in data["types"]] == ["bug"]
    assert data["labels"] == {"bug": "Bug report", "unban": "Unban request"}
    assert [entry["id"] for entry in data["withheld"]] == ["unban"], \
        "the desk must say WHICH type it kept back, or an empty picker reads as an empty config"


@pytest.mark.asyncio
async def test_ticket_types_withholds_nothing_from_a_reporter_who_keeps_the_type(pool, store,
                                                                              monkeypatch,
                                                                              banned_config):
    store.players[4711] = "a" * 32
    ban_reader(monkeypatch, banned=True)
    data = (await ticket_actions.ticket_types(linked(pool))).data

    assert [entry["id"] for entry in data["types"]] == ["bug", "unban"]
    assert data["withheld"] == []
    assert data["labels"] == {"bug": "Bug report", "unban": "Unban request"}


def test_the_answers_entries_become_typed_entries_again():
    """``types.from_dicts`` re-states an ANSWER, so a surface never re-validates a config it lacks."""
    answered = [{"id": "bug", "label": "Bug report", "help": "Something is broken.",
                 "banned_only": False},
                {"id": "unban", "label": "Unban request", "help": "", "banned_only": True},
                {"label": "no id"}, {}]
    found = types.from_dicts(answered)
    assert [(entry.id, entry.label, entry.help, entry.banned_only) for entry in found] == [
        ("bug", "Bug report", "Something is broken.", False),
        ("unban", "Unban request", "", True)]
    assert types.from_dicts(None) == []


@pytest.mark.asyncio
async def test_ticket_types_keeps_the_unban_type_for_a_reporter_with_no_linked_player(pool, store,
                                                                                      monkeypatch,
                                                                                      banned_config):
    """Nobody can tell whether an unlinked reporter is banned, so the appeal stays reachable."""
    calls: list = []
    ban_reader(monkeypatch, banned=False, calls=calls)
    result = await ticket_actions.ticket_types(linked(pool, discord_id=9999))

    assert [entry["id"] for entry in result.data["types"]] == ["bug", "unban"]
    assert calls == [], "no player is linked, so there is no ban state to read"


@pytest.mark.asyncio
async def test_ticket_types_keeps_the_unban_type_for_the_console(pool, store, monkeypatch,
                                                                 banned_config):
    """The console files on somebody's behalf, so it must never lose the type."""
    store.players[4711] = "a" * 32
    calls: list = []
    ban_reader(monkeypatch, banned=False, calls=calls)
    console = make_ctx(pool, backend="discord", subject="4711", roles=("DCS Admin",))
    result = await ticket_actions.ticket_types(console)

    assert [entry["id"] for entry in result.data["types"]] == ["bug", "unban"]
    assert calls == []


@pytest.mark.asyncio
async def test_ticket_types_keeps_the_unban_type_when_the_ban_reader_is_absent(pool, store,
                                                                               monkeypatch,
                                                                               banned_config):
    """An installation without the mission plugin cannot tell — and a maybe is a yes."""
    store.players[4711] = "a" * 32
    result = await ticket_actions.ticket_types(linked(pool))
    assert [entry["id"] for entry in result.data["types"]] == ["bug", "unban"]


@pytest.mark.asyncio
async def test_open_ticket_refuses_the_unban_type_from_a_linked_unbanned_reporter(pool, store, bot,
                                                                                  monkeypatch,
                                                                                  banned_config):
    """A crafted request is not the page: the WRITE refuses the same caller the picker hides it for."""
    store.players[4711] = "a" * 32
    ban_reader(monkeypatch, banned=False)
    result = await ticket_actions.open_ticket(linked(pool), ticket_type="unban", subject="s",
                                              body="b")

    assert result.success is False
    assert result.message == BANNED_ONLY
    assert not store.tickets, "a refused type wrote a ticket row"


@pytest.mark.asyncio
async def test_open_ticket_files_the_unban_type_from_an_unlinked_reporter(pool, store, bot,
                                                                          monkeypatch,
                                                                          banned_config):
    calls: list = []
    ban_reader(monkeypatch, banned=False, calls=calls)
    result = await ticket_actions.open_ticket(linked(pool, discord_id=9999), ticket_type="unban",
                                              subject="s", body="b")

    assert result.success, result.message
    assert [row["ticket_type"] for row in store.tickets.values()] == ["unban"]
    assert calls == []


@pytest.mark.asyncio
async def test_open_ticket_files_the_unban_type_from_the_console(pool, store, bot, monkeypatch,
                                                                banned_config):
    store.players[4711] = "a" * 32
    ban_reader(monkeypatch, banned=False)
    console = make_ctx(pool, backend="discord", subject="4711", roles=("DCS Admin",))
    result = await ticket_actions.open_ticket(console, ticket_type="unban", subject="s", body="b")
    assert result.success, result.message


def test_the_sample_config_carries_the_banned_only_key():
    """The sample is what a configured install copies, so it must declare the same three things."""
    from core.utils.yaml_helper import new_yaml

    path = _REPO_ROOT / "samples" / "plugins" / "tickets.yaml"
    document = new_yaml().load(path.read_text(encoding="utf-8"))
    entries = document["DEFAULT"]["types"]

    marked = [entry for entry in entries if entry.get("banned_only") is True]
    assert [entry["id"] for entry in marked] == ["ban"]
    assert marked[0]["label"] == "Unban request"
    assert [entry["label"] for entry in entries].count("Other") == 1
    assert all(entry.get("banned_only", False) is False
               for entry in entries if entry["id"] != "ban")


def test_the_schema_declares_the_banned_only_key():
    text = (_REPO_ROOT / "plugins" / "tickets" / "schemas" / "tickets_schema.yaml")\
        .read_text(encoding="utf-8")
    assert "\n    banned_only:\n" in text, "the schema does not declare the per-type boolean"
    assert "type: bool" in text.split("banned_only:", 1)[1].split("desc:", 1)[0]


def test_the_refusal_sentence_survives_gettext_in_every_shipped_catalog():
    """The nine shipped catalogs carry the sentence AND their compiled ``.mo`` serves it."""
    import gettext

    path = Path(__file__).resolve().parent
    catalogs = sorted(item.parent.parent.name
                      for item in (path.parent / "locale").glob("*/LC_MESSAGES/tickets.po"))
    assert len(catalogs) == 9, f"the desk ships {len(catalogs)} catalogs, expected nine"
    for language in catalogs:
        text = (path.parent / "locale" / language / "LC_MESSAGES" / "tickets.po")\
            .read_text(encoding="utf-8")
        assert f'msgid "{BANNED_ONLY}"' in text, f"{language}: tickets.po lacks the refusal"
        translations = gettext.translation("tickets", localedir=str(path.parent / "locale"),
                                           languages=[language], fallback=True)
        resolved = translations.gettext(BANNED_ONLY)
        assert resolved != BANNED_ONLY, f"{language}: the compiled catalog still renders English"


# ------------------------------- 14. a ticket that goes quiet: auto-close, and retention made real
#
# The sweep is not an ACTION (nobody calls it through ``call_action``), so it is pinned on its own
# function: ``run_sweep`` over the same driver double. Every rule below is stated twice — once in the
# SQL the double models and once in the test — so a statement that loses a clause fails here.

#: The block an operator writes to switch the close-on-silence on: 7 quiet days, warned 2 days before.
SWEEP_ON = {"enabled": True, "after_days": 7, "warn_days": 2}

#: What the desk writes in the thread, and what it stamps on the ticket when it closes one.
WARNING_TEXT = "This ticket closes itself in 2 day(s) unless somebody answers."
RESOLUTION_TEXT = "Closed automatically after 7 day(s) without an answer."


def sweep_config(config, *, auto_close=None, retention=0) -> dict:
    """The plugin config ONE pass reads: the fixture's type list and store, plus the two rules."""
    resolved = dict(config)
    resolved["retention_days"] = retention
    if auto_close is not None:
        resolved["auto_close"] = auto_close
    return resolved


def quiet_for(store, ticket_id: int, *, days: int = 0, hours: int = 0,
              system: bool = False) -> None:
    """Backdate a ticket's answers so the newest one is exactly that old on the store's clock.

    Only the messages a PERSON wrote move (``system=False``): the desk's own warning is left where it
    was, which is what makes "this silence was already warned" and "an answer ended it" different
    states instead of the same timestamp arithmetic.
    """
    moment = store.now - timedelta(days=days, hours=hours)
    rows = [row for row in store.messages
            if row["ticket_id"] == ticket_id and (system or row["author_kind"] != "system")]
    for offset, row in enumerate(reversed(rows)):
        row["created_at"] = (moment - timedelta(seconds=offset)).isoformat()


def later(store, *, days: int = 0, hours: int = 0) -> None:
    """Move the sweep's clock forward, the way real time passes for rows already written."""
    store.now = store.now + timedelta(days=days, hours=hours)


def closed_long_ago(store, ticket_id: int, *, days: int) -> None:
    """Stamp a closed ticket's ``closed_at`` that many days before the store's clock."""
    store.tickets[ticket_id]["closed_at"] = (store.now - timedelta(days=days)).isoformat()


async def close_one(pool, ticket_id: int) -> None:
    """Close a ticket through the ordinary action, so the row is a real closed ticket."""
    closed = await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id, resolution="done")
    assert closed.success, closed.message


def system_rows(store, ticket_id: int) -> list[dict]:
    """The desk's own lines in one thread — a warning is one of these, never a member's words."""
    return [row for row in store.messages
            if row["ticket_id"] == ticket_id and row["author_kind"] == "system"]


# ------------------------------------------------------------------ the block and its defaults

def test_the_auto_close_block_parses_with_the_shipped_defaults():
    """The three keys, the shipped values, and OFF: a missing file closes nobody's ticket."""
    assert const.AUTO_CLOSE_DEFAULTS == {"enabled": False, "after_days": 7, "warn_days": 2}
    assert const.auto_close_settings({}) == {"enabled": False, "after_days": 7, "warn_days": 2}
    assert const.auto_close_settings(None) == {"enabled": False, "after_days": 7, "warn_days": 2}
    assert const.auto_close_settings({"auto_close": {}}) == \
        {"enabled": False, "after_days": 7, "warn_days": 2}
    assert const.auto_close_settings({"auto_close": {"enabled": True}}) == \
        {"enabled": True, "after_days": 7, "warn_days": 2}


def test_only_the_boolean_true_switches_the_close_on():
    """``yes`` is a string and ``1`` is a number: neither is an answer to \"close their tickets\"."""
    for stated in ("yes", "true", 1, 0, None, [], {}):
        block = const.auto_close_settings({"auto_close": {"enabled": stated}})
        assert block["enabled"] is False, f"{stated!r} switched the sweep on"


def test_a_day_count_nobody_can_read_falls_back_to_the_shipped_one(caplog):
    """A hand-edited zero or a word must not close a ticket on a number the desk cannot read back."""
    with caplog.at_level("WARNING", logger="plugins.tickets.const"):
        block = const.auto_close_settings(
            {"auto_close": {"enabled": True, "after_days": 0, "warn_days": "soon"}})

    assert block["after_days"] == 7 and block["warn_days"] == 2
    messages = [record.getMessage() for record in caplog.records]
    assert any("auto_close.after_days" in message for message in messages), messages
    assert any("auto_close.warn_days" in message for message in messages), messages


def test_retention_days_reads_zero_where_no_window_is_stated():
    """``0`` is the state of every install today: nothing is ever purged."""
    assert const.retention_days({}) == 0
    assert const.retention_days(None) == 0
    assert const.retention_days({"retention_days": 30}) == 30
    assert const.retention_days({"retention_days": 0}) == 0


def test_a_retention_nobody_can_read_falls_back_to_keeping_everything(caplog):
    """The fail-SAFE direction: an unreadable window deletes nothing rather than more."""
    with caplog.at_level("WARNING", logger="plugins.tickets.const"):
        assert const.retention_days({"retention_days": -1}) == 0
        assert const.retention_days({"retention_days": "monthly"}) == 0

    assert any("retention_days" in record.getMessage() for record in caplog.records)


def test_the_sample_the_schema_and_the_readme_carry_the_block_the_code_reads():
    """One block in four places — the defaults, the sample an operator copies, the schema, the docs."""
    from core.utils.yaml_helper import new_yaml

    sample = new_yaml().load((_REPO_ROOT / "samples" / "plugins" / "tickets.yaml")
                             .read_text(encoding="utf-8"))
    assert sample["DEFAULT"]["auto_close"] == const.AUTO_CLOSE_DEFAULTS
    assert sample["DEFAULT"]["retention_days"] == 0

    schema = (_REPO_ROOT / "plugins" / "tickets" / "schemas" / "tickets_schema.yaml")\
        .read_text(encoding="utf-8")
    assert "schema;tickets_auto_close_schema:" in schema, "the schema does not declare the block"
    assert "auto_close:\n      include: 'tickets_auto_close_schema'" in schema, \
        "the schema never attaches the block to a plugin instance"
    for key in ("enabled", "after_days", "warn_days"):
        assert f"\n    {key}:\n" in schema.split("tickets_auto_close_schema:", 1)[1], key

    readme = (_REPO_ROOT / "plugins" / "tickets" / "README.md").read_text(encoding="utf-8")
    assert "auto_close:" in readme and "retention_days" in readme


def test_the_two_new_sentences_survive_gettext_in_every_shipped_catalog():
    """The nine catalogs carry both sentences AND their compiled ``.mo`` answers them translated."""
    import gettext

    here = Path(__file__).resolve().parent
    catalogues = sorted(item.parent.parent.name
                        for item in (here.parent / "locale").glob("*/LC_MESSAGES/tickets.po"))
    assert len(catalogues) == 9, f"the desk ships {len(catalogues)} catalogs, expected nine"
    for language in catalogues:
        po = here.parent / "locale" / language / "LC_MESSAGES" / "tickets.po"
        text = po.read_text(encoding="utf-8")
        for sentence in (ticket_actions.AUTO_CLOSE_WARNING, ticket_actions.AUTO_CLOSED_RESOLUTION):
            source = str(sentence)      # the msgid, not the rendered sentence
            assert f'msgid "{source}"' in text, f"{language}: tickets.po lacks {source!r}"
            translations = gettext.translation("tickets", localedir=str(here.parent / "locale"),
                                               languages=[language], fallback=True)
            assert translations.gettext(source) != source, \
                f"{language}: the compiled catalog still renders {source!r} in English"


# ------------------------------------------------ 14a. a pass that is switched off costs nothing

@pytest.mark.asyncio
async def test_a_sweep_that_is_switched_off_runs_no_query_at_all(pool, store, bot, config):
    """OFF is not \"a query that finds nothing\": the config is read and no connection is opened."""
    ticket_id = await open_one(pool, bot)
    quiet_for(store, ticket_id, days=30)
    store.statements.clear()

    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, retention=0))

    assert done == {"warned": [], "closed": [], "purged": []}
    assert store.statements == [], "a disabled sweep must not reach the database at all"
    assert store.tickets[ticket_id]["closed_at"] is None


@pytest.mark.asyncio
async def test_the_shipped_config_closes_and_purges_nothing(pool, store, bot, config):
    """The control for \"today's behaviour is unchanged\": no block, no window, no effect."""
    quiet_one = await open_one(pool, bot)
    quiet_for(store, quiet_one, days=90)
    closed_one = await open_one(pool, bot, subject="old")
    await close_one(pool, closed_one)
    closed_long_ago(store, closed_one, days=900)

    done = await ticket_actions.run_sweep(pool, config=sweep_config(config))

    assert done == {"warned": [], "closed": [], "purged": []}
    assert store.tickets[quiet_one]["closed_at"] is None
    assert closed_one in store.tickets, "the default keeps a closed ticket for ever"


# ------------------------------------------------------------- 14b. the quiet-time boundary

@pytest.mark.asyncio
async def test_a_ticket_whose_last_word_is_staffs_does_not_close_before_the_window(pool, store, bot,
                                                                                  config):
    """6 days 23 hours of quiet is NOT 7 days: the ticket stays open, and is due its warning."""
    ticket_id = await open_one(pool, bot, scope_token="Host A")
    answered = await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id,
                                                      body="looking into it")
    assert answered.success, answered.message
    quiet_for(store, ticket_id, days=6, hours=23)

    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    assert done["closed"] == [], "a ticket inside its window was closed"
    assert store.tickets[ticket_id]["closed_at"] is None
    assert done["warned"] == [ticket_id], "the warning is due at 5 days of quiet"


@pytest.mark.asyncio
async def test_a_ticket_past_the_window_closes_through_the_ordinary_close(pool, store, bot, config,
                                                                         store_root):
    """7 days and 1 hour of quiet closes it: the row, the frozen record, the files and the audit."""
    opened = await ticket_actions.open_ticket(
        reporter(pool), ticket_type="bug", subject="ACMI", body="see the file",
        uploads=[upload("track.acmi", b"acmi-bytes")])
    ticket_id = int(opened.data["ticket_id"])
    assert (await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id,
                                                   body="looking")).success
    path = store_root / str(ticket_id) / store.attachments[0]["stored_name"]
    assert path.exists()
    quiet_for(store, ticket_id, days=7, hours=1)

    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    assert done["closed"] == [ticket_id]
    row = store.tickets[ticket_id]
    assert row["status"] == "closed" and row["closed_at"] is not None
    assert row["closed_by"] == const.AUTO_CLOSE_KEY == "auto:silence", \
        "the closer is a constant, never a member name"
    assert row["resolution"] == RESOLUTION_TEXT, "the closing words name the number of days"
    assert row["transcript"] is not None, "the close froze a transcript"
    assert not path.exists(), "the close wiped the ticket's files"
    assert store.attachments[0]["wiped_at"] is not None
    events = [entry[0] for entry in bot.entries]
    assert any(f"auto-closed ticket #{ticket_id} after 7 days without an answer" in event
               for event in events), events
    assert bot.entries[-1][2] == const.AUTO_CLOSE_KEY, "the audit names the desk, not a person"


@pytest.mark.asyncio
async def test_an_unanswered_ticket_goes_quiet_like_any_other(pool, store, bot, config):
    """No special case for \"nobody ever answered\": the reporter's own words are the last answer."""
    ticket_id = await open_one(pool, bot)
    quiet_for(store, ticket_id, days=6, hours=23)
    assert (await ticket_actions.run_sweep(
        pool, config=sweep_config(config, auto_close=SWEEP_ON)))["closed"] == []

    quiet_for(store, ticket_id, days=7, hours=1)
    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    assert done["closed"] == [ticket_id]
    assert store.tickets[ticket_id]["resolution"] == RESOLUTION_TEXT


@pytest.mark.asyncio
async def test_a_ticket_with_no_message_at_all_is_measured_from_the_moment_it_was_opened(
        pool, store, bot, config):
    """``opened_at`` is the fallback clock — a thread nobody has written in is measured from the open."""
    ticket_id = await open_one(pool, bot)
    store.messages = [row for row in store.messages if row["ticket_id"] != ticket_id]
    store.tickets[ticket_id]["opened_at"] = (store.now - timedelta(days=6, hours=23)).isoformat()
    assert (await ticket_actions.run_sweep(
        pool, config=sweep_config(config, auto_close=SWEEP_ON)))["closed"] == []

    store.tickets[ticket_id]["opened_at"] = (store.now - timedelta(days=7, hours=1)).isoformat()
    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    assert done["closed"] == [ticket_id]


@pytest.mark.asyncio
async def test_a_closed_ticket_is_never_touched_by_the_silence_rule(pool, store, bot, config):
    """Only ``open`` and ``accepted`` are candidates: a finished conversation is not reopened."""
    ticket_id = await open_one(pool, bot)
    await close_one(pool, ticket_id)
    stamp = store.tickets[ticket_id]["closed_at"]
    quiet_for(store, ticket_id, days=60, system=True)

    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    assert done["closed"] == [] and done["warned"] == []
    assert store.tickets[ticket_id]["closed_at"] == stamp, "the close was rewritten"


@pytest.mark.asyncio
async def test_one_run_handles_a_bounded_batch_and_the_next_takes_the_rest(pool, store, bot, config,
                                                                          monkeypatch):
    """A backlog is worked off by the following ticks, not by one unbounded transaction."""
    monkeypatch.setattr(ticket_actions, "SWEEP_BATCH", 2)
    tickets = [await open_one(pool, bot, subject=f"t{index}") for index in range(3)]
    for ticket_id in tickets:
        quiet_for(store, ticket_id, days=9)

    first = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))
    second = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    assert len(first["closed"]) == 2, "the batch bound was not the one the sweep states"
    assert len(second["closed"]) == 1
    assert sorted(first["closed"] + second["closed"]) == sorted(tickets)


# --------------------------------------------------------------- 14c. the warning, once per silence

@pytest.mark.asyncio
async def test_the_warning_is_one_visible_system_message_the_reporter_reads(pool, store, bot, config):
    """ONE line in the thread, not hidden, and the reporter is the audience it is written for."""
    ticket_id = await open_one(pool, bot)
    quiet_for(store, ticket_id, days=5)

    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    assert done["warned"] == [ticket_id]
    warnings = system_rows(store, ticket_id)
    assert len(warnings) == 1
    assert warnings[0]["body"] == WARNING_TEXT
    assert warnings[0]["hidden"] is False, "a warning the reporter cannot read is not a warning"
    assert warnings[0]["author_key"] == const.AUTO_CLOSE_KEY

    seen = await ticket_actions.get_ticket(reporter(pool), ticket_id=ticket_id)
    assert seen.success, seen.message
    assert WARNING_TEXT in [row["body"] for row in seen.data["messages"]]


@pytest.mark.asyncio
async def test_the_warning_is_written_at_most_once_per_silence(pool, store, bot, config):
    """A second pass over the same quiet ticket writes nothing more."""
    ticket_id = await open_one(pool, bot)
    quiet_for(store, ticket_id, days=5)

    once = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))
    twice = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    assert once["warned"] == [ticket_id]
    assert twice["warned"] == [], "the same silence was warned twice"
    assert len(system_rows(store, ticket_id)) == 1


@pytest.mark.asyncio
async def test_an_answer_after_the_warning_makes_a_later_warning_possible(pool, store, bot, config):
    """The marker is the silence, not the ticket: an answer ends it and the next one warns again."""
    ticket_id = await open_one(pool, bot)
    quiet_for(store, ticket_id, days=5)
    assert (await ticket_actions.run_sweep(
        pool, config=sweep_config(config, auto_close=SWEEP_ON)))["warned"] == [ticket_id]

    answered = await ticket_actions.post_ticket_reply(reporter(pool), ticket_id=ticket_id,
                                                      body="still broken")
    assert answered.success, answered.message
    later(store, days=5, hours=1)

    again = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    assert again["warned"] == [ticket_id], "the answer did not clear the warning marker"
    assert len(system_rows(store, ticket_id)) == 2


@pytest.mark.asyncio
async def test_the_warning_does_not_postpone_the_close_it_announces(pool, store, bot, config):
    """The clock reads the last ANSWER: the desk's own warning line is not somebody answering."""
    ticket_id = await open_one(pool, bot)
    quiet_for(store, ticket_id, days=5)
    assert (await ticket_actions.run_sweep(
        pool, config=sweep_config(config, auto_close=SWEEP_ON)))["warned"] == [ticket_id]

    later(store, days=2, hours=1)

    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    assert done["closed"] == [ticket_id], "the warning postponed the close it announced"


@pytest.mark.asyncio
async def test_a_ticket_due_a_close_is_not_warned_first_in_the_same_run(pool, store, bot, config):
    """A backlog must not get \"closes in 2 days\" and a close in one pass."""
    ticket_id = await open_one(pool, bot)
    quiet_for(store, ticket_id, days=8)

    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    assert done["closed"] == [ticket_id]
    assert done["warned"] == []
    assert system_rows(store, ticket_id) == [], "a pointless warning was written before the close"


@pytest.mark.asyncio
async def test_a_warn_days_of_zero_writes_no_warning_at_all(pool, store, bot, config):
    """``warn_days: 0`` is the operator switching the warning off, not a warning one day early."""
    ticket_id = await open_one(pool, bot)
    quiet_for(store, ticket_id, days=6)

    done = await ticket_actions.run_sweep(
        pool, config=sweep_config(config, auto_close={"enabled": True, "after_days": 7,
                                                      "warn_days": 0}))

    assert done["warned"] == [] and done["closed"] == []
    assert system_rows(store, ticket_id) == []


@pytest.mark.asyncio
async def test_a_pass_that_closes_nothing_logs_nothing(pool, store, bot, config, caplog):
    """An empty run is silent; a close is ONE info line naming the ticket and the days."""
    ticket_id = await open_one(pool, bot)
    with caplog.at_level("DEBUG", logger="plugins.tickets.actions"):
        await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))
    assert [record.getMessage() for record in caplog.records
            if record.name.startswith("plugins.tickets")] == []

    quiet_for(store, ticket_id, days=7, hours=1)
    caplog.clear()
    with caplog.at_level("INFO", logger="plugins.tickets.actions"):
        await ticket_actions.run_sweep(pool, config=sweep_config(config, auto_close=SWEEP_ON))

    lines = [record.getMessage() for record in caplog.records
             if record.name == "plugins.tickets.actions"]
    assert len(lines) == 1, lines
    assert f"#{ticket_id}" in lines[0] and "7 days" in lines[0]


# ------------------------------------------------------------------ 14d. retention_days, made real

async def _closed_ticket(pool, bot, *, subject="retention") -> int:
    """A ticket closed through the ordinary action, so the row is a real closed ticket."""
    opened = await ticket_actions.open_ticket(reporter(pool), ticket_type="bug", subject=subject,
                                              body="body")
    ticket_id = int(opened.data["ticket_id"])
    await close_one(pool, ticket_id)
    return ticket_id


@pytest.mark.asyncio
async def test_the_audit_entry_outlives_a_purged_ticket(pool, store, bot, config, store_root):
    """A closed ticket past the window goes with its thread, its file rows and its views."""
    opened = await ticket_actions.open_ticket(
        reporter(pool), ticket_type="bug", subject="old", body="body",
        uploads=[upload("track.acmi", b"acmi-bytes")])
    ticket_id = int(opened.data["ticket_id"])
    stored = store.attachments[0]["stored_name"]
    assert (await ticket_actions.get_ticket(reporter(pool), ticket_id=ticket_id)).success
    await close_one(pool, ticket_id)
    closed_long_ago(store, ticket_id, days=31)
    # the close already removed the bytes; a purge still owns whatever a hand put back
    path = store_root / str(ticket_id) / stored
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"leftover")
    assert (ticket_id, "local:reporter") in store.seen, "the view row this purge has to remove"

    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, retention=30))

    assert done["purged"] == [ticket_id]
    assert ticket_id not in store.tickets, "the ticket row itself was left behind"
    assert [row for row in store.messages if row["ticket_id"] == ticket_id] == []
    assert [row for row in store.attachments if row["ticket_id"] == ticket_id] == []
    assert (ticket_id, "local:reporter") not in store.seen, "the views of a purged ticket survived"
    assert not path.exists(), "the bytes of a purged ticket survived"
    events = [entry[0] for entry in bot.entries]
    assert any(f"purged ticket #{ticket_id}" in event and "kept 30 days" in event
               for event in events), events


@pytest.mark.asyncio
async def test_a_closed_ticket_inside_the_window_survives(pool, store, bot, config):
    """29 days closed inside a 30-day window: nothing is deleted, and nothing is asked twice."""
    ticket_id = await _closed_ticket(pool, bot)
    closed_long_ago(store, ticket_id, days=29)

    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, retention=30))

    assert done["purged"] == []
    assert ticket_id in store.tickets
    assert [row for row in store.messages if row["ticket_id"] == ticket_id]


@pytest.mark.asyncio
async def test_an_open_ticket_is_never_purged_however_old(pool, store, bot, config):
    """The window is measured on ``closed_at``: an open ticket has none at all."""
    ticket_id = await open_one(pool, bot)
    quiet_for(store, ticket_id, days=900)

    done = await ticket_actions.run_sweep(pool, config=sweep_config(config, retention=30))

    assert done["purged"] == []
    assert ticket_id in store.tickets


@pytest.mark.asyncio
async def test_a_purge_that_fails_is_a_warning_naming_the_ticket_and_the_run_continues(
        pool, store, bot, config, caplog):
    """One locked row never ends the sweep. (The double models the failure, not the rollback: on a
    live server the failed purge's own rows stay, because its transaction never commits.)"""
    first = await _closed_ticket(pool, bot, subject="locked")
    second = await _closed_ticket(pool, bot, subject="fine")
    for ticket_id in (first, second):
        closed_long_ago(store, ticket_id, days=45)
    store.locked = {first}

    with caplog.at_level("WARNING", logger="plugins.tickets.actions"):
        done = await ticket_actions.run_sweep(pool, config=sweep_config(config, retention=30))

    assert done["purged"] == [second], "the run stopped at the ticket that failed"
    assert first in store.tickets
    warnings = [record.getMessage() for record in caplog.records]
    assert any(f"#{first}" in message and "purged" in message for message in warnings), warnings


@pytest.mark.asyncio
async def test_a_purged_ticket_whose_file_is_gone_warns_and_the_purge_stands(
        pool, store, bot, config, store_root, caplog):
    """A byte a hand deleted is ONE warning naming the ticket; the rows still go."""
    opened = await ticket_actions.open_ticket(
        reporter(pool), ticket_type="bug", subject="file", body="body",
        uploads=[upload("track.acmi", b"acmi-bytes")])
    ticket_id = int(opened.data["ticket_id"])
    stored = store.attachments[0]["stored_name"]
    await close_one(pool, ticket_id)
    closed_long_ago(store, ticket_id, days=40)
    # a row that still claims its bytes, with the bytes gone
    store.attachments[0]["wiped_at"] = None
    (store_root / str(ticket_id) / stored).unlink(missing_ok=True)

    with caplog.at_level("WARNING", logger="plugins.tickets.actions"):
        done = await ticket_actions.run_sweep(pool, config=sweep_config(config, retention=30))

    assert done["purged"] == [ticket_id]
    assert ticket_id not in store.tickets
    warnings = [record.getMessage() for record in caplog.records]
    assert any(f"#{ticket_id}" in message and "already gone" in message for message in warnings), \
        warnings


@pytest.mark.asyncio
async def test_the_purge_of_one_ticket_never_touches_the_other_threads(pool, store, bot, config):
    """The delete is per ticket: a purged id leaves every other ticket's rows alone."""
    old = await _closed_ticket(pool, bot, subject="old")
    young = await _closed_ticket(pool, bot, subject="young")
    closed_long_ago(store, old, days=60)
    closed_long_ago(store, young, days=1)

    await ticket_actions.run_sweep(pool, config=sweep_config(config, retention=30))

    assert young in store.tickets
    assert [row for row in store.messages if row["ticket_id"] == young], \
        "a purged ticket's delete reached another thread"


# ------------------------------------------- the mission plugin's ban read (the owning seam)
#
# The ``bans`` table is the mission plugin's, so the state is read THERE and the desk asks it by
# qualname. The double below models the ONE statement's semantics — including its own ``now()``:
# ``banned_until > now()`` is applied to the rows, and a statement that dropped the predicate fails
# the pin instead of silently answering expired bans.

#: A named placeholder in a statement — the mirror of the ``%s`` the driver refuses a mapping for.
_NAMED_PLACEHOLDER = re.compile(r"%\([A-Za-z_]\w*\)s")


class _BansCursor:
    def __init__(self, pool):
        self.pool = pool

    async def execute(self, statement, params=None):
        self.statement = " ".join(str(statement).split())
        # The driver's own binding rules: psycopg refuses a MAPPING for ``%s`` and a SEQUENCE for a
        # named placeholder. A double that accepted either would let a broken call site pass here.
        if isinstance(params, Mapping) and "%s" in self.statement:
            raise TypeError("positional placeholders (%s) require a sequence of parameters")
        if params is not None and not isinstance(params, Mapping) \
                and _NAMED_PLACEHOLDER.search(self.statement):
            raise TypeError("named placeholders require a mapping of parameters")
        self.params = dict(params or {})

    def __aiter__(self):
        async def rows():
            found = await self.pool.active(self.statement, self.params)
            for row in found:
                yield row
        return rows()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _BansConnection:
    def __init__(self, pool):
        self.pool = pool

    def cursor(self, row_factory=None):
        return _BansCursor(self.pool)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _BansPool:
    """The ``bans`` table as the read sees it: active rows only, filtered on the statement's ``now()``."""

    def __init__(self, rows, now):
        self.rows = rows
        self.now = now

    def connection(self):
        return _BansConnection(self)

    async def active(self, statement, params):
        assert "FROM bans" in statement, f"not a read of the ban table: {statement}"
        assert "banned_until >" in statement, \
            f"the statement answers expired bans too: {statement}"
        return [row for row in self.rows
                if row["ucid"] == params["ucid"] and row["banned_until"] > self.now]


def _ban_rows(now):
    return [
        {"ucid": "a" * 32, "server_name": None, "reason": "cheating",
         "banned_until": now + timedelta(days=3)},
        {"ucid": "a" * 32, "server_name": "SRS-1", "reason": "teamkills",
         "banned_until": now - timedelta(days=1)},
        {"ucid": "b" * 32, "server_name": "SRS-1", "reason": "old",
         "banned_until": now - timedelta(minutes=1)},
    ]


@pytest.mark.asyncio
async def test_the_mission_ban_read_answers_the_active_bans_of_a_banned_player():
    mission_actions = importlib.import_module("plugins.mission.actions")
    now = datetime(2026, 6, 1, 12, 0)
    answer = await mission_actions.player_bans(make_ctx(_BansPool(_ban_rows(now), now)),
                                               ucid="a" * 32)

    assert answer.success, answer.message
    assert answer.data["banned"] is True
    assert len(answer.data["bans"]) == 1, "an EXPIRED ban was answered as active"
    entry = answer.data["bans"][0]
    assert set(entry) == {"server", "reason", "until"}
    assert entry["server"] is None, "a bot-wide ban names no server"
    assert entry["reason"] == "cheating"


@pytest.mark.asyncio
async def test_the_mission_ban_read_answers_not_banned_for_a_player_without_an_active_ban():
    mission_actions = importlib.import_module("plugins.mission.actions")
    now = datetime(2026, 6, 1, 12, 0)
    pool = _BansPool(_ban_rows(now), now)

    expired = await mission_actions.player_bans(make_ctx(pool), ucid="b" * 32)
    nobody = await mission_actions.player_bans(make_ctx(pool), ucid="c" * 32)

    assert expired.data["banned"] is False and expired.data["bans"] == []
    assert nobody.data["banned"] is False and nobody.data["bans"] == []


@pytest.mark.asyncio
async def test_the_mission_ban_read_refuses_a_caller_it_cannot_read_for():
    """A refusal — never ``banned: false`` — so the desk can tell "cannot tell" from "not banned"."""
    mission_actions = importlib.import_module("plugins.mission.actions")
    now = datetime(2026, 6, 1, 12, 0)

    machine = await mission_actions.player_bans(
        make_ctx(_BansPool(_ban_rows(now), now), transport=TRANSPORT_SERVICE), ucid="a" * 32)
    no_pool = await mission_actions.player_bans(make_ctx(None), ucid="a" * 32)
    malformed = await mission_actions.player_bans(make_ctx(_BansPool([], now)), ucid="nope")

    for answer in (machine, no_pool, malformed):
        assert answer.success is False
        assert "banned" not in (answer.data or {})


def test_the_ban_statement_binds_the_ucid_by_name():
    """The module binds by NAME everywhere else; a ``%s`` here is a mapping the driver refuses."""
    mission_actions = importlib.import_module("plugins.mission.actions")
    statement = " ".join(mission_actions._ACTIVE_BANS_SQL.split())

    assert "WHERE ucid = %(ucid)s" in statement, statement
    assert "%s" not in statement, f"a positional placeholder in a by-name statement: {statement}"


@pytest.mark.asyncio
async def test_the_ban_double_refuses_a_mapping_for_a_positional_statement():
    """Red proof for the old call shape: psycopg's own sentence, raised by the double itself."""
    pool = _BansPool([], datetime(2026, 6, 1, 12, 0))
    positional = "SELECT server_name FROM bans WHERE ucid = %s AND banned_until > now()"

    async with _BansConnection(pool).cursor() as cursor:
        with pytest.raises(TypeError, match=r"positional placeholders \(%s\) "
                                            r"require a sequence of parameters"):
            await cursor.execute(positional, {"ucid": "a" * 32})


@pytest.mark.asyncio
async def test_the_ban_double_refuses_a_sequence_for_a_named_statement():
    """The mirror image: a named placeholder needs a mapping, as the driver says."""
    pool = _BansPool([], datetime(2026, 6, 1, 12, 0))
    named = "SELECT server_name FROM bans WHERE ucid = %(ucid)s AND banned_until > now()"

    async with _BansConnection(pool).cursor() as cursor:
        with pytest.raises(TypeError, match=r"named placeholders require a mapping of parameters"):
            await cursor.execute(named, ("a" * 32,))


# ------------------------------------- 12. the inbox search finds what the page SHOWS


async def _two_named_tickets(pool, store) -> tuple[int, int]:
    """Reporter A (name ``someone else``, first message ``Special K joined``) and reporter B
    (subject ``Special K ban``) — neither discoverable by the reporter column of the other."""
    opened_a = await ticket_actions.open_ticket(
        make_ctx(pool, backend="local", subject="alpha", display="someone else"),
        ticket_type="bug", subject="a private matter", body="Special K joined",
        scope_token="Host A")
    assert opened_a.success, opened_a.message
    ticket_a = int(opened_a.data["ticket_id"])
    store.tickets[ticket_a].update({"reporter_name": "someone else",
                                    "reporter_ucid": "ucid-alpha-42",
                                    "reporter_key": "local:alpha",
                                    "reporter_discord_id": 4242424242})

    opened_b = await ticket_actions.open_ticket(
        make_ctx(pool, backend="local", subject="bravo", display="nobody in particular"),
        ticket_type="bug", subject="Special K ban", body="Please look.", scope_token="Host A")
    assert opened_b.success, opened_b.message
    return ticket_a, int(opened_b.data["ticket_id"])


@pytest.mark.asyncio
async def test_a_search_finds_the_subject_and_the_conversation(pool, store, bot, config):
    """A word on the page is a word found: the subject line and the thread, not just the reporter."""
    ticket_a, ticket_b = await _two_named_tickets(pool, store)

    found = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"),
                                              query="special")

    assert found.success, found.message
    assert {row["id"] for row in found.data["tickets"]} == {ticket_a, ticket_b}


@pytest.mark.asyncio
async def test_a_search_still_finds_the_three_reporter_columns(pool, store, bot, config):
    """The control: the name, the ucid, the key and the decimal Discord id keep answering."""
    ticket_a, _ = await _two_named_tickets(pool, store)
    staffer = staff(pool)

    for term in ("someone", "alpha-42", "local:alpha", "424242"):
        answer = await ticket_actions.list_tickets(staffer, statuses=("open", "accepted"),
                                                   query=term)
        assert answer.success, answer.message
        assert [row["id"] for row in answer.data["tickets"]] == [ticket_a], term


@pytest.mark.asyncio
async def test_a_search_finds_the_linked_players_name(pool, store, bot, config):
    """The roster's name for the ticket's ucid is printed on the page, so it is searched — and the
    MANUAL link wins exactly as the linked-player read orders it."""
    ticket_a, _ = await _two_named_tickets(pool, store)
    store.link_player("ucid-alpha-42", "Automatic Nash", manual=False)
    store.link_player("ucid-alpha-42", "Manual Nash", manual=True)

    found = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"),
                                              query="manual nash")
    assert [row["id"] for row in found.data["tickets"]] == [ticket_a]

    not_the_link = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"),
                                                     query="automatic nash")
    assert not_the_link.data["tickets"] == [], \
        "the search read the automatic row the linked-player query does not answer"


@pytest.mark.asyncio
async def test_a_hidden_note_is_searched_only_for_a_caller_who_may_read_it(pool, store, bot,
                                                                         config):
    """Staff find a ticket by a word only their own hidden note holds; the reporter never does."""
    owner = make_ctx(pool, backend="local", subject="charlie", display="the reporter")
    opened = await ticket_actions.open_ticket(owner, ticket_type="bug", subject="nothing to see",
                                              body="hello", scope_token="Host A")
    assert opened.success, opened.message
    ticket_c = int(opened.data["ticket_id"])
    store.tickets[ticket_c]["reporter_name"] = "the reporter"
    note = await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_c,
                                                  body="pest: watch this one", hidden=True)
    assert note.success, note.message

    theirs = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"),
                                              query="pest")
    assert theirs.success, theirs.message
    assert [row["id"] for row in theirs.data["tickets"]] == [ticket_c]

    mine = await ticket_actions.list_tickets(owner, mine=True, statuses=("open", "accepted"),
                                             query="pest")
    assert mine.success, mine.message
    assert mine.data["tickets"] == [], "a reporter found their ticket by a hidden note"

    searches = [statement for statement in store.statements if "m.body ILIKE" in statement]
    assert any("NOT m.hidden" in statement for statement in searches), \
        "the reporter's read must narrow the message predicate to the visible notes"
    assert any("NOT m.hidden" not in statement for statement in searches), \
        "staff must search the hidden notes too"


@pytest.mark.asyncio
async def test_the_search_term_is_bound_once_per_fact_and_never_interpolated(pool, store, bot,
                                                                           config):
    """One escaped pattern, seven binds: a term carrying SQL is a term, not a clause."""
    await open_one(pool, bot, scope_token="Host A")
    hostile = "special') OR (TRUE"

    answer = await ticket_actions.list_tickets(staff(pool), statuses=("open",), query=hostile)

    assert answer.success, answer.message
    assert answer.data["tickets"] == []
    searches = [statement for statement in store.statements if "m.body ILIKE" in statement]
    assert searches, "the message body is not searched at all"
    for statement in searches:
        assert hostile not in statement
        # the statement text carries no literal wildcard for the driver to read as a placeholder;
        # the whole pattern is ONE value, bound once per searched fact
        assert "'%'" not in statement and "'%' ||" not in statement, statement
        assert len(re.findall(r"LIKE\s+%s", statement, re.IGNORECASE)) == 7, statement
        assert "ESCAPE '!'" in statement


def test_the_driver_reader_refuses_a_literal_percent_in_the_text():
    """The guard itself: the check above is the DRIVER's, and it rejects the shape that never ran.

    The refusal is reproduced on the exact statement the desk shipped — a ``'%'`` in the query text —
    so a double that stopped validating could not pass this pin's sibling silently.
    """
    with pytest.raises(ProgrammingError) as refusal:
        _driver_query("SELECT id FROM tk_tickets WHERE subject "
                      "ILIKE '%' || %s || '%' ESCAPE '!'", ("special",))
    assert "placeholder" in str(refusal.value)


@pytest.mark.asyncio
async def test_the_search_statement_is_accepted_by_the_driver(pool, store, bot, config):
    """The search the desk builds is ACCEPTED by psycopg's own reader, with its seven bindings.

    No server: ``PostgresQuery.convert`` is the parse every real execute runs first, so a statement
    that passes here is one the driver would hand over instead of refusing.
    """
    await open_one(pool, bot, scope_token="Host A")

    answer = await ticket_actions.list_tickets(staff(pool), statuses=("open",), query="special")

    assert answer.success, answer.message
    searches = [statement for statement in store.statements if "m.body ILIKE" in statement]
    assert searches, "the message body is not searched at all"
    fragment, values = reads._inbox_filter(reporter_key=None, query="special", tokens=None)
    assert values == ["%special%"] * 7, "the pattern is not one value bound once per fact"
    parsed = _driver_query("SELECT id FROM tk_tickets t WHERE TRUE" + fragment, values)
    assert re.findall(rb"\$\d+", parsed.query) == [b"$1", b"$2", b"$3", b"$4", b"$5", b"$6", b"$7"]


@pytest.mark.asyncio
async def test_a_wildcard_in_the_term_matches_that_character(pool, store, bot, config):
    """``%`` and ``_`` typed into the search stay LITERAL: no match here, one match there.

    The escaping survives the change of shape: the pattern is escaped BEFORE the wildcards are
    wrapped around it, so a term holding ``100%`` does not search the whole table.
    """
    ticket_id, _ = await _two_named_tickets(pool, store)
    store.tickets[ticket_id]["subject"] = "kick at 100% load"
    other = int((await ticket_actions.open_ticket(
        make_ctx(pool, backend="local", subject="delta", display="someone else"),
        ticket_type="bug", subject="kick at 100 percent load", body="Please look.",
        scope_token="Host A")).data["ticket_id"])

    found = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"),
                                              query="100%")
    assert found.success, found.message
    assert [row["id"] for row in found.data["tickets"]] == [ticket_id], \
        "the '%' was a wildcard: the term matched a ticket that does not hold it"
    assert other not in {row["id"] for row in found.data["tickets"]}

    underscore = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"),
                                                   query="100_")
    assert [row["id"] for row in underscore.data["tickets"]] == [], \
        "the '_' matched a character instead of itself"


@pytest.mark.asyncio
async def test_a_search_finds_the_term_in_each_of_the_seven_facts(pool, store, bot, config):
    """One term, seven facts: subject, message body, reporter name, ucid, Discord id, key, roster.

    Each is seeded on its OWN ticket, so a search answering one id proves that fact is searched —
    through the double, whose every statement is parsed by the driver's own reader.
    """
    seeded = "zebra-term"
    ctx = staff(pool)
    opened = await ticket_actions.open_ticket(
        make_ctx(pool, backend="local", subject="zeta", display="someone"),
        ticket_type="bug", subject="nothing in particular", body="hello", scope_token="Host A")
    ticket_id = int(opened.data["ticket_id"])
    for field, value in (("subject", f"about {seeded}"),
                         ("reporter_name", f"name {seeded}"),
                         ("reporter_ucid", f"ucid-{seeded}"),
                         ("reporter_key", f"local:{seeded}"),
                         ("reporter_discord_id", 424242)):
        store.tickets[ticket_id][field] = value
        answer = await ticket_actions.list_tickets(ctx, statuses=("open", "accepted"),
                                                    query=str(value))
        assert [row["id"] for row in answer.data["tickets"]] == [ticket_id], field
        if field == "reporter_ucid":
            store.link_player(str(value), f"roster {seeded}")
            linked = await ticket_actions.list_tickets(ctx, statuses=("open", "accepted"),
                                                       query=f"roster {seeded}")
            assert [row["id"] for row in linked.data["tickets"]] == [ticket_id], "roster name"

    body = await ticket_actions.post_ticket_reply(ctx, ticket_id=ticket_id,
                                                  body=f"the body says {seeded}")
    assert body.success, body.message
    found = await ticket_actions.list_tickets(ctx, statuses=("open", "accepted"),
                                              query=seeded)
    assert [row["id"] for row in found.data["tickets"]] == [ticket_id], "message body"

