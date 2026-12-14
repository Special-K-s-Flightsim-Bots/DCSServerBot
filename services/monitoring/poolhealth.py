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
The first cause that matches is the cause worth fixing. The capacity comparison runs against the
ceiling that actually applies — the tighter of ``max_connections`` and the role's own limit, or the
operator's ``connection_ceiling`` — and the advice is one node's share of it, never the whole
ceiling.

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
    "raise_pool_action",
    "resolve_ceiling",
    "per_node_budget",
    "LEAKED_TX_SECONDS",
    "SLOW_QUERY_SECONDS",
    "CAPACITY_SHARE",
    "STATEMENT_CHARS",
    "CONNECTIONS_RESERVED",
    "LEVEL_WARN",
    "LEVEL_ALERT",
    "LEVEL_RECOVERY",
    "LEVEL_NOTE",
    "DEFAULT_WARN_MINUTES",
    "DEFAULT_ALERT_WAIT_MS",
    "CEILING_MAX_CONNECTIONS",
    "CEILING_ROLE",
    "CEILING_CONFIG",
    "no_wait_action",
]

#: A session idle inside a transaction for longer than this holds a connection the pool cannot use.
LEAKED_TX_SECONDS = 30
#: An active query longer than this is slow enough to explain an empty pool.
SLOW_QUERY_SECONDS = 10
#: At or above this share of the ceiling a bigger pool only steals slots from others.
CAPACITY_SHARE = 0.70
#: Characters of a statement a message carries, so one line stays one line.
STATEMENT_CHARS = 160

#: Connections the server keeps for psql, admin work and the monitoring itself before any pool.
CONNECTIONS_RESERVED = 3

#: The ceiling came from ``max_connections``: the server's own figure.
CEILING_MAX_CONNECTIONS = "max_connections"
#: The ceiling came from the role's own ``rolconnlimit``, which is what a managed server enforces.
CEILING_ROLE = "role"
#: The ceiling came from ``thresholds.Pool.connection_ceiling``: a cap enforced outside Postgres.
CEILING_CONFIG = "config"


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


def resolve_ceiling(max_connections: Any = None, role_limit: Any = None,
                    connection_ceiling: Any = None) -> tuple[int, str]:
    """The connection ceiling in force and where it was read from, as ``(value, source)``.

    ``connection_ceiling`` (config) wins outright: a pooler can cap a role below anything Postgres
    reports, and the operator knows their own plan. Otherwise the tighter of ``max_connections`` and
    the role's ``rolconnlimit`` counts — a managed server hands out the role's limit, not the
    server's. An unlimited role (-1, no read, an unusable value) leaves ``max_connections`` in
    charge; ``0`` with ``CEILING_MAX_CONNECTIONS`` means nothing could be read at all.
    """
    try:
        if connection_ceiling is not None and int(connection_ceiling) > 0:
            return int(connection_ceiling), CEILING_CONFIG
    except (TypeError, ValueError):
        pass
    try:
        limit = int(max_connections) if max_connections else 0
    except (TypeError, ValueError):
        limit = 0
    try:
        role = int(role_limit) if role_limit else 0
    except (TypeError, ValueError):
        role = 0
    if role > 0 and (limit <= 0 or role < limit):
        return role, CEILING_ROLE
    return limit, CEILING_MAX_CONNECTIONS


def per_node_budget(ceiling: int, node_count: int = 1) -> int:
    """The connections one node's pool may hold: the ceiling less the reserve, split by the nodes.

    Every node draws from the same ceiling, so a pool bigger than this competes with its siblings.
    ``0`` means the ceiling is unknown and no budget can be named.
    """
    try:
        limit = int(ceiling)
        nodes = max(1, int(node_count or 1))
    except (TypeError, ValueError):
        return 0
    if limit <= 0:
        return 0
    return max(1, (limit - CONNECTIONS_RESERVED) // nodes)


def _ceiling_source(source: str, ceiling: int) -> str:
    """The ceiling's provenance in the operator's words; empty when it is ``max_connections``.

    Postgres' own figure needs no introduction. A role limit and a configured cap do: they explain
    why a pool the operator sized from ``max_connections`` does not fit.
    """
    if source == CEILING_ROLE:
        return f"the server allows {ceiling} connections: your role's limit"
    if source == CEILING_CONFIG:
        return f"{ceiling} connections allowed by connection_ceiling from config"
    return ""


def _ceiling_short(source: str) -> str:
    """The provenance as a parenthesis for the action line, empty for ``max_connections``."""
    if source == CEILING_ROLE:
        return " (your role's limit)"
    if source == CEILING_CONFIG:
        return " (connection_ceiling from config)"
    return ""


def _nodes_known(node_count: Any) -> int | None:
    """How many nodes share the ceiling, or ``None`` when the count could not be read."""
    try:
        nodes = int(node_count)
    except (TypeError, ValueError):
        return None
    return nodes if nodes > 0 else None


def _ceiling_share(ceiling: int, source: str, node_count: Any, budget: int) -> str:
    """How the ceiling is divided between the nodes, in the operator's words.

    A known node count states it and names one pool's share. An unreadable count keeps the same
    sentence without a number: a made-up node count would produce a made-up budget.
    """
    provenance = _ceiling_short(source)
    nodes = _nodes_known(node_count)
    if nodes is None:
        return (f"the nodes share the {ceiling} connections{provenance} and "
                f"{CONNECTIONS_RESERVED} are kept free for psql and admin, so no single pool may "
                f"hold more than {budget}")
    return (f"{ceiling} connections{provenance} are shared by {nodes} "
            f"{'node' if nodes == 1 else 'nodes'}, so this pool's share is {budget} "
            f"({CONNECTIONS_RESERVED} kept free for psql and admin)")


def raise_pool_action(pool_max: int | None, *, ceiling: int = 0,
                      source: str = CEILING_MAX_CONNECTIONS, node_count: Any = 1) -> str:
    """The edit for a pool smaller than its load, sized to the connections actually left over.

    ``pool_max`` is the pool's current size. The ceiling and the number of nodes sharing it decide
    the largest honest pool: a raise is offered only while its value still fits that budget. When it
    does not, the budget is the value to set, and a bigger pool is said to need a bigger ceiling
    first — the pool is not the thing to raise.
    """
    budget = per_node_budget(ceiling, node_count)
    if pool_max and budget:
        if budget >= pool_max * 2:
            return (f"in nodes.yaml set {NODE_PLACEHOLDER} > database.pool_max: {pool_max} -> "
                    f"{pool_max * 2}.")
        return (f"in nodes.yaml set {NODE_PLACEHOLDER} > database.pool_max: {pool_max} -> "
                f"{budget}. {_ceiling_share(ceiling, source, node_count, budget)}: a bigger pool "
                f"needs a bigger connection limit.")
    if pool_max:
        return (f"in nodes.yaml set {NODE_PLACEHOLDER} > database.pool_max: {pool_max} -> "
                f"{pool_max * 2}, once the database's connection limit allows it.")
    return f"in nodes.yaml set {NODE_PLACEHOLDER} > database.pool_max to a bigger value"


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


def _lower_clause(pool_max: int | None, *, ceiling: int, source: str, node_count: Any,
                  budget: int) -> str:
    """The half of an action that resizes the pool: the value to set and why that value."""
    edit = "nodes.yaml > " + NODE_PLACEHOLDER + " > database.pool_max"
    if not budget:
        when = f" (currently {pool_max})" if pool_max else ""
        return f"lower {edit} to one node's share of the ceiling{when}"
    if pool_max and budget < pool_max:
        text = f"lower {edit}: {pool_max} -> {budget}"
    elif pool_max:
        text = f"keep {edit} at {pool_max}"
    else:
        text = f"set {edit} to {budget} or less"
    return f"{text}, because {_ceiling_share(ceiling, source, node_count, budget)}"


def _capacity_action(ceiling: int, source: str, pool_max: int | None,
                     node_count: Any) -> str:
    """The edit for a database with no slots left: raise the limit that is actually in force.

    Recommending ``max_connections`` to a role-limited owner is the advice that costs them their
    database, so the sentence names the source the ceiling came from and nothing else — a key the
    operator never set cannot be raised. The alternative is the same in every variant, carries the
    value that fits the budget, and warns that a bigger pool makes it worse.
    """
    measured = f" (currently {ceiling})" if ceiling else ""
    if source == CEILING_ROLE:
        raise_part = (f"raise your database user's connection limit{measured} or your database "
                      "provider's connection plan, ")
    elif source == CEILING_CONFIG:
        raise_part = (f"raise thresholds.Pool.connection_ceiling{measured} if your plan allows "
                      "it, ")
    else:
        raise_part = (f"raise max_connections in your Postgres configuration{measured} and restart "
                      "the database service, ")
    lower = _lower_clause(pool_max, ceiling=ceiling, source=source, node_count=node_count,
                          budget=per_node_budget(ceiling, node_count or 1))
    return f"{raise_part}or {lower}. A bigger bot pool makes this worse."


def _capacity(sessions: list[Any], *, max_connections: int | None,
              pool_max: int | None, role_limit: int | None = None,
              connection_ceiling: int | None = None, node_count: int = 1) -> Verdict:
    used = len(sessions)
    ceiling, source = resolve_ceiling(max_connections, role_limit, connection_ceiling)
    # An unreadable ceiling is treated as "at the ceiling": never recommend a bigger pool blind.
    share = used / ceiling if ceiling > 0 else 1.0
    ceiling_text = f"{ceiling}" if ceiling else "an unknown number of"
    # the server's own figure is context for the advice, never the subject of the sentence
    facts: tuple[str, ...] = ()
    if ceiling:
        facts = (f"the database itself has {used} of {ceiling_text} connections in use",)
        provenance = _ceiling_source(source, ceiling)
        if provenance:
            facts += (provenance,)
    if share < CAPACITY_SHARE:
        return Verdict(
            CAUSE_UNDERSIZED,
            "The pool is smaller than this load: requests waited for a connection while every "
            "connection in the pool was in use",
            raise_pool_action(pool_max, ceiling=ceiling, source=source, node_count=node_count),
            facts)
    return Verdict(
        CAUSE_AT_CAPACITY,
        f"The database is nearly out of connection slots: {used} of {ceiling_text} connections "
        "are in use, so the pool has no room to grow",
        _capacity_action(ceiling, source, pool_max, node_count))


def interpret_activity(rows: Iterable[Any], *, now: datetime, max_connections: int | None,
                       pool_name: str, pool_max: int | None = None,
                       exclude_pid: Any = None, role_limit: int | None = None,
                       connection_ceiling: int | None = None,
                       node_count: int = 1) -> Verdict:
    """Read one ``pg_stat_activity`` snapshot and name the cause, in priority order.

    *rows* are mappings (or objects) carrying ``pid``, ``state``, ``query``, ``query_start``,
    ``state_change``, ``xact_start``, ``wait_event_type``, ``wait_event`` and ``blocking_pids``
    (``pg_blocking_pids(pid)``, filled by the caller's own query). *exclude_pid* drops the
    diagnostic's own session when the caller did not already filter it out.

    The comparison runs against the ceiling that actually applies — see :func:`resolve_ceiling` —
    and the advice is a per-node budget, because every node's pool draws from the same
    connections: *role_limit* is the session's ``rolconnlimit``, *connection_ceiling* the operator's
    override, *node_count* how many nodes share the database.
    """
    sessions = [row for row in rows if _pid(row) != exclude_pid]
    for verdict in (_leaked_transaction(sessions, now),
                    _slow_queries(sessions, now, pool_max),
                    _lock_chain(sessions, now)):
        if verdict is not None:
            return verdict
    return _capacity(sessions, max_connections=max_connections, pool_max=pool_max,
                     role_limit=role_limit, connection_ceiling=connection_ceiling,
                     node_count=node_count)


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
