"""Turn pool-critical signals and one ``pg_stat_activity`` read into a verdict and one action.

Pure functions only: no connection, no clock, no logging. The service does the I/O and the
rendering; everything that decides *what is wrong* and *what the operator should do* lives here,
so a verdict can be pinned with constructed rows and no database.

A :class:`Verdict` carries the sentence that says what happened, the single edit that fixes it and
the measured facts that justify them. ``render()`` puts the sentence and its facts on the first
line, ends that line with the pool and the node, and puts ``Do this: <edit>`` on the second line.
Every verdict therefore ends with an instruction the operator can act on.

Priority order while interpreting activity: a leaked session (a connection held by an unfinished
request) outranks slow queries, which outrank a lock chain, which outranks the capacity comparison.
The first cause that matches is the cause worth fixing.

The wording is written for the bot operator, who edits ``nodes.yaml`` and the Postgres
configuration — never for the developer who reads this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

__all__ = [
    "Verdict",
    "PoolState",
    "classify_connect_error",
    "interpret_activity",
    "should_warn",
    "not_assessed",
    "LEAKED_TX_SECONDS",
    "SLOW_QUERY_SECONDS",
    "CAPACITY_SHARE",
    "STATEMENT_CHARS",
    "LEVEL_WARN",
    "LEVEL_ALERT",
    "LEVEL_RECOVERY",
    "LEVEL_NOTE",
    "DEFAULT_WARN_MINUTES",
    "DEFAULT_ALERT_WAIT_MS",
    "no_wait_action",
]

#: A session idle inside a transaction for longer than this holds a connection the pool cannot use.
LEAKED_TX_SECONDS = 30
#: An active query longer than this is slow enough to explain an empty pool.
SLOW_QUERY_SECONDS = 10
#: At or above this share of ``max_connections`` a bigger pool only steals slots from others.
CAPACITY_SHARE = 0.70
#: Characters of a statement a message carries, so one line stays one line.
STATEMENT_CHARS = 160

CAUSE_OUT_OF_CONNECTIONS = "out of connections"
CAUSE_UNREACHABLE = "database unreachable"
CAUSE_LEAKED_TX = "leaked transaction"
CAUSE_SLOW = "slow queries"
CAUSE_LOCK = "lock chain"
CAUSE_UNDERSIZED = "undersized pool"
CAUSE_AT_CAPACITY = "server at capacity"
CAUSE_NOT_ASSESSED = "federation database - not assessed"

#: Placeholder for the node name inside an action; ``render()`` fills it in.
NODE_PLACEHOLDER = "{node}"

#: The edit for a server that is out of connection slots: no bot setting reaches it.
ACTION_OUT_OF_CONNECTIONS = (
    "raise max_connections in your Postgres configuration, for example 100 to 150, and restart "
    "the database service. Nothing in nodes.yaml can fix this.")
#: The edit for a server that does not answer at all: no bot setting reaches it either.
ACTION_UNREACHABLE = (
    "check that the Postgres service is running and reachable from this machine. Nothing in "
    "nodes.yaml can fix this.")
ACTION_LEAKED_TX = (
    "restart the bot on " + NODE_PLACEHOLDER + " to release it. If it comes back, send us this "
    "message: nothing in nodes.yaml prevents it.")
ACTION_LOCK = (
    "nothing in nodes.yaml unlocks it: restart the bot on " + NODE_PLACEHOLDER + " if it does not "
    "clear within a minute.")
ACTION_NOT_ASSESSED = (
    "check the federation database itself; nodes.yaml > " + NODE_PLACEHOLDER + " > cluster.url "
    "points at it.")

LEVEL_WARN = "warn"
LEVEL_ALERT = "alert"
LEVEL_RECOVERY = "recovery"
#: Not a message level: the pool was full and nobody waited, so the minute is logged, not sent.
LEVEL_NOTE = "note"

#: Default ``thresholds.Pool`` values; a config block overrides them.
DEFAULT_WARN_MINUTES = 3
DEFAULT_ALERT_WAIT_MS = 5000


def raise_pool_action(pool_max: int | None) -> str:
    """The edit for a pool that is smaller than the load: raise it, with the value to set.

    ``pool_max`` is the pool's current size; a message that cannot read it names the key alone.
    """
    if pool_max:
        edit = (f"in nodes.yaml set {NODE_PLACEHOLDER} > database.pool_max: {pool_max} -> "
                f"{pool_max * 2}")
    else:
        edit = f"in nodes.yaml set {NODE_PLACEHOLDER} > database.pool_max to a bigger value"
    return f"{edit}. Keep all nodes' pools together below about 70 % of the database's max_connections."


def slow_action(pool_max: int | None) -> str:
    """The edit for slow queries: a bigger pool only buys headroom, the queries are the problem."""
    head = ("nothing in nodes.yaml is wrong. If it repeats at the same time every day it is a "
            "scheduled job; ")
    if pool_max:
        return head + (f"raising nodes.yaml > {NODE_PLACEHOLDER} > database.pool_max: {pool_max} -> "
                       f"{pool_max * 2} only buys headroom.")
    return head + ("raising nodes.yaml > " + NODE_PLACEHOLDER +
                   " > database.pool_max only buys headroom.")


def no_wait_action(pool_max: int | None) -> str:
    """The advice for a pool that was full and delayed nobody: nothing to fix, a size to consider.

    A pool whose connections all come back in under a millisecond is at a healthy maximum, so the
    edit is offered as a choice for a growing load, never as a fix for a fault.
    """
    if pool_max:
        edit = (f"if you expect this load to grow, in nodes.yaml set {NODE_PLACEHOLDER} > "
                f"database.pool_max: {pool_max} -> {pool_max * 2}")
    else:
        edit = (f"if you expect this load to grow, raise nodes.yaml > {NODE_PLACEHOLDER} > "
                "database.pool_max")
    return f"nothing needs to change now: no request waited for a connection. {edit}."


@dataclass(frozen=True)
class Verdict:
    """What is wrong with one pool, in the operator's words, and the one edit that fixes it."""

    cause: str
    happened: str
    action: str
    facts: tuple[str, ...] = ()

    def render(self, pool: str | None = None, node: str | None = None,
               observed: str | None = None) -> str:
        """Two lines: what happened (with its numbers and facts), then ``Do this: <edit>``.

        *pool* and *node* close the first line and fill the node into the edit; *observed* is the
        pool's own measurement and leads the first line, so the numbers in the operator's own pool
        are the subject and the server-wide figure in *facts* is only its context. Both are
        optional so a caller that only logs the verdict still gets a complete sentence and its
        instruction.
        """
        head = self.happened
        if self.facts:
            head = f"{head} ({'; '.join(self.facts)})"
        segments = [observed] if observed else []
        segments.append(head)
        if pool and node:
            segments.append(f"{pool} on {node}")
        elif pool or node:
            segments.append(str(pool or node))
        action = self.action.replace(NODE_PLACEHOLDER, node or "this node")
        body = " \u2014 ".join(segments)
        return f"{body}\nDo this: {action}"


@dataclass
class PoolState:
    """The debounce state of one ``(node, pool)`` pair.

    ``warn_minutes`` and ``alert_wait_ms`` are the resolved ``thresholds.Pool`` values. ``zeroed``
    counts the consecutive minutes the pool reported no available connection; ``recovered`` counts
    the consecutive minutes it has had one since the incident was reported. ``waited`` records that
    a caller waited for a connection during the current empty stint; ``noted`` records that the
    empty-without-a-wait case has already been logged for this incident.
    """

    warn_minutes: int = DEFAULT_WARN_MINUTES
    alert_wait_ms: int = DEFAULT_ALERT_WAIT_MS
    warned: bool = False
    level: str | None = None
    zeroed: int = 0
    recovered: int = 0
    waited: bool = False
    noted: bool = False


def not_assessed() -> Verdict:
    """The verdict for a federation pool, whose database may be another DBMS altogether."""
    return Verdict(
        CAUSE_NOT_ASSESSED,
        "The federation database was not checked: it can be a different database server, so this "
        "pool's numbers are not diagnosed",
        ACTION_NOT_ASSESSED)


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _short(value: Any, limit: int = STATEMENT_CHARS) -> str:
    """*value* on one line, cut at *limit* characters."""
    text = " ".join(_text(value).split())
    if len(text) <= limit:
        return text
    return text[:limit - 1] + "\u2026"


def _field(row: Any, name: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)


def _pid(row: Any) -> Any:
    return _field(row, "pid")


def _state(row: Any) -> str:
    return _text(_field(row, "state"))


def _as_utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _age(seconds_from: Any, now: datetime) -> float | None:
    started = _as_utc(seconds_from)
    if started is None:
        return None
    return (now - started).total_seconds()


def _idle_age(row: Any, now: datetime) -> float | None:
    """How long *row* has been idle inside its transaction: ``state_change``, else ``xact_start``."""
    return _age(_field(row, "state_change"), now) or _age(_field(row, "xact_start"), now)


def _query_age(row: Any, now: datetime) -> float | None:
    return _age(_field(row, "query_start"), now)


def classify_connect_error(exc: BaseException) -> Verdict:
    """The verdict for a diagnostic connection that could not be opened — no query needed.

    ``SQLSTATE 53300`` (``too many clients already``) is the loudest answer there is: the server
    has no connection left to hand out, so the pool's own size is irrelevant and must not be
    raised. Any other connect error leaves the server unassessed and unreachable.
    """
    sqlstate = _text(getattr(exc, "sqlstate", None))
    reason = _short(exc, 160) or exc.__class__.__name__
    lowered = reason.lower()
    if sqlstate == "53300" or "too many clients already" in lowered \
            or "remaining connection slots are reserved" in lowered:
        return Verdict(
            CAUSE_OUT_OF_CONNECTIONS,
            "The database refused the connection because it has no free connection slots left",
            ACTION_OUT_OF_CONNECTIONS,
            (f"the server said: {reason}",))
    return Verdict(
        CAUSE_UNREACHABLE,
        "The database is not answering at all: the bot could not connect, so every pool on this "
        "node is stalled",
        ACTION_UNREACHABLE,
        (reason,))


def _leaked_transaction(sessions: list[Any], now: datetime) -> Verdict | None:
    candidates: list[tuple[float, Any]] = []
    for row in sessions:
        if _state(row).startswith("idle in transaction"):
            age = _idle_age(row, now)
            if age is not None and age > LEAKED_TX_SECONDS:
                candidates.append((age, row))
    if not candidates:
        return None
    age, _ = max(candidates, key=lambda item: item[0])
    minutes = max(1, int(round(age / 60)))
    return Verdict(
        CAUSE_LEAKED_TX,
        f"An unfinished database request is holding a connection: one session has been open for "
        f"{minutes} {'minute' if minutes == 1 else 'minutes'}, which kept the pool empty",
        ACTION_LEAKED_TX)


def _slow_queries(sessions: list[Any], now: datetime,
                  pool_max: int | None = None) -> Verdict | None:
    slow: list[tuple[float, Any]] = []
    for row in sessions:
        if _state(row) != "active":
            continue
        age = _query_age(row, now)
        if age is not None and age > SLOW_QUERY_SECONDS:
            slow.append((age, row))
    if not slow:
        return None
    slow.sort(key=lambda item: item[0], reverse=True)
    age, row = slow[0]
    return Verdict(
        CAUSE_SLOW,
        f"The database was slow, not full: {len(slow)} "
        f"{'query' if len(slow) == 1 else 'queries'} ran longer than {SLOW_QUERY_SECONDS} seconds, "
        f"the longest {age:.0f} seconds, so the pool had nothing free",
        slow_action(pool_max),
        (f"query: {_short(_field(row, 'query'), 80)}",))


def _lock_chain(sessions: list[Any], now: datetime) -> Verdict | None:
    waiting = [row for row in sessions if _text(_field(row, "wait_event_type")) == "Lock"]
    if not waiting:
        return None
    oldest = max(waiting, key=lambda row: _query_age(row, now) or 0)
    age = _query_age(oldest, now) or 0
    return Verdict(
        CAUSE_LOCK,
        f"Database requests are waiting behind a lock: one query has waited {age:.0f} seconds for "
        "another request to finish, so the pool had nothing free",
        ACTION_LOCK)


def _capacity(sessions: list[Any], *, max_connections: int | None,
              pool_max: int | None) -> Verdict:
    used = len(sessions)
    ceiling = int(max_connections) if max_connections else 0
    # An unreadable ceiling is treated as "at the ceiling": never recommend a bigger pool blind.
    share = used / ceiling if ceiling > 0 else 1.0
    ceiling_text = f"{ceiling}" if ceiling else "an unknown number of"
    # the server's own figure is context for the advice, never the subject of the sentence
    context = ((f"the database itself has {used} of {ceiling_text} connections in use",)
               if ceiling else ())
    if share < CAPACITY_SHARE:
        return Verdict(
            CAUSE_UNDERSIZED,
            "The pool is smaller than this load: requests waited for a connection while every "
            "connection in the pool was in use",
            raise_pool_action(pool_max),
            context)
    return Verdict(
        CAUSE_AT_CAPACITY,
        f"The database is nearly out of connection slots: {used} of {ceiling_text} connections "
        "are in use, so the pool has no room to grow",
        f"raise max_connections in your Postgres configuration ({used} of {ceiling_text} used) "
        "and restart the database service, or lower nodes.yaml > " + NODE_PLACEHOLDER + " > "
        "database.pool_max. A bigger bot pool makes this worse.")


def interpret_activity(rows: Iterable[Any], *, now: datetime, max_connections: int | None,
                       pool_name: str, pool_max: int | None = None,
                       exclude_pid: Any = None) -> Verdict:
    """Read one ``pg_stat_activity`` snapshot and name the cause, in priority order.

    *rows* are mappings (or objects) carrying ``pid``, ``state``, ``query``, ``query_start``,
    ``state_change``, ``xact_start``, ``wait_event_type``, ``wait_event`` and ``blocking_pids``
    (``pg_blocking_pids(pid)``, filled by the caller's own query). *exclude_pid* drops the
    diagnostic's own session when the caller did not already filter it out.
    """
    sessions = [row for row in rows if _pid(row) != exclude_pid]
    for verdict in (_leaked_transaction(sessions, now),
                    _slow_queries(sessions, now, pool_max),
                    _lock_chain(sessions, now)):
        if verdict is not None:
            return verdict
    return _capacity(sessions, max_connections=max_connections, pool_max=pool_max)


def should_warn(state: PoolState, *, available: int, wait_ms: float, minutes_zeroed: int,
                pool_timeout: bool = False) -> tuple[str | None, bool]:
    """Decide whether this minute earns a message, and whether the incident is over.

    Returns ``(level, rearm)``. ``level`` is one of ``LEVEL_WARN``, ``LEVEL_ALERT``,
    ``LEVEL_RECOVERY``, ``LEVEL_NOTE`` or ``None``; ``rearm`` says the pool has recovered for
    ``warn_minutes`` and a new incident may be reported. ``minutes_zeroed`` is the caller's count of
    consecutive minutes at zero available connections; ``state`` is mutated as the incident evolves
    so one message is sent per incident, re-armed only after ``warn_minutes`` of recovery.

    A full pool is not by itself a fault: ``LEVEL_WARN`` needs one of the empty minutes in which a
    caller waited. A pool that stays full without delaying anybody is ``LEVEL_NOTE``, once per
    incident, and its numbers are logged rather than pushed.
    """
    escalating = wait_ms > state.alert_wait_ms or pool_timeout
    if escalating:
        if state.warned and state.level == LEVEL_ALERT:
            return None, False
        state.warned = True
        state.level = LEVEL_ALERT
        state.recovered = 0
        return LEVEL_ALERT, False
    if available == 0:
        state.recovered = 0
        if wait_ms > 0:
            state.waited = True
        if state.warned:
            return None, False
        if minutes_zeroed >= state.warn_minutes:
            if state.waited:
                state.warned = True
                state.level = LEVEL_WARN
                return LEVEL_WARN, False
            if not state.noted:
                state.noted = True
                return LEVEL_NOTE, False
        return None, False
    # the pool has connections again
    state.waited = False
    if not state.warned:
        return None, False
    state.recovered += 1
    if state.recovered >= state.warn_minutes:
        state.warned = False
        state.level = None
        state.recovered = 0
        state.noted = False
        return LEVEL_RECOVERY, True
    return None, False
