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
operator's ``connection_ceiling`` — and the advice is one node's share of it, less the pools that
node already runs: a node holds ``AsyncPool`` *and* ``SyncPool``, ``ClusterPool`` on a federated
node and the webservice's pool, and every one of them draws from the same ceiling.

The wording is written for the bot operator, who edits ``nodes.yaml`` and the Postgres
configuration — never for the developer who reads this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from core.const import (DEFAULT_POOL_MAX, DEFAULT_POOL_MAX_SYNC, POOL_SIZE_FLOOR,
                        derived_pool_max_sync)

__all__ = [
    "Verdict",
    "PoolState",
    "NodePools",
    "NodeBudget",
    "classify_connect_error",
    "interpret_activity",
    "should_warn",
    "mean_wait_ms",
    "not_assessed",
    "raise_pool_action",
    "resolve_ceiling",
    "per_node_budget",
    "node_budget",
    "POOL_KEYS",
    "DEFAULT_POOL_MAX",
    "DEFAULT_POOL_MAX_SYNC",
    "POOL_SIZE_FLOOR",
    "derived_pool_max_sync",
    "DEFAULT_POOL_MAX_WEB",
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
    "level_reason",
    "level_duration",
    "level_trigger",
    "ALERT_THRESHOLD_KEY",
    "WARN_THRESHOLD_KEY",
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

#: The webservice's own pool (``services/webservice/db_pool.py``) at its default size.
DEFAULT_POOL_MAX_WEB = 8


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

#: The config key that shrinks each pool a node runs beside ``database.pool_max``.
POOL_KEYS = {
    "SyncPool": "nodes.yaml > " + NODE_PLACEHOLDER + " > database.pool_max_sync",
    "ClusterPool": "main.yaml > database.pool_max",
    "WebServicePool": "services/webservice.yaml > db_pool_max",
}

#: The pool's own settings: ``(file, key, needs_node_placeholder)``. Empty for a pool this
#: module does not know, so the advice falls back to a generic sentence instead of guessing.
POOL_TARGETS = {
    "AsyncPool": ("nodes.yaml", "database.pool_max", True),
    "SyncPool": ("nodes.yaml", "database.pool_max_sync", True),
    "WebServicePool": ("config/services/webservice.yaml", "db_pool_max", False),
    "ClusterPool": ("main.yaml", "database.pool_max", False),
}


def _pool_target(pool_name: str | None) -> tuple[str, str, bool] | None:
    """The file and key that size *pool_name*, or ``None`` for an unknown pool."""
    return POOL_TARGETS.get(pool_name or "")


def _raise_label(pool_name: str | None) -> str:
    """How the advice names the setting it resizes: ``{node} > database.pool_max``."""
    target = _pool_target(pool_name)
    if target is None:
        return f"the pool that owns the name {pool_name or 'this pool'}"
    file, key, needs_node = target
    if needs_node:
        return f"{NODE_PLACEHOLDER} > {key}"
    return key


def _edit_lead(pool_name: str | None) -> str | None:
    """``in <file> set <setting>`` for a known pool, ``None`` for an unknown one."""
    target = _pool_target(pool_name)
    if target is None:
        return None
    file, key, needs_node = target
    if needs_node:
        return f"in {file} set {NODE_PLACEHOLDER} > {key}"
    return f"in {file} set {key}"


def _unknown_pool_action(pool_name: str | None, pool_max: int | None) -> str:
    """The generic edit for a pool this module has no configuration path for."""
    currently = f" (currently {pool_max})" if pool_max else ""
    return (f"raise the pool that owns this name ({pool_name or 'this pool'}){currently} in its "
            f"own configuration.")


def mean_wait_ms(wait_ms: Any, queued: Any) -> float:
    """The average wait per queued request: the minute's total wait divided by requests queued.

    ``requests_wait_ms`` is a SUM over the minute and ``requests_queued`` counts the requests that
    had to wait; with nobody queued there is no per-request wait to report.
    """
    try:
        total = float(wait_ms or 0)
    except (TypeError, ValueError):
        total = 0.0
    try:
        count = int(queued or 0)
    except (TypeError, ValueError):
        count = 0
    return total / count if count > 0 else 0.0


def _queued_count(wait_ms: Any, queued: Any) -> int:
    """The queued count, inferring one request when a caller supplied only a wait."""
    if queued is None:
        try:
            return 1 if float(wait_ms or 0) > 0 else 0
        except (TypeError, ValueError):
            return 0
    try:
        return int(queued or 0)
    except (TypeError, ValueError):
        return 0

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
#: The edit for a role whose own connection limit is used up: the node's pools all draw from it.
ACTION_ROLE_OUT_OF_CONNECTIONS = (
    "lower the node's pools rather than raise them: your database user's connection limit is "
    "shared by AsyncPool (database.pool_max), SyncPool (database.pool_max_sync), ClusterPool "
    "(main.yaml > database.pool_max) and the webservice's db_pool_max, so a bigger pool makes this "
    "worse. Nothing in nodes.yaml raises a database user's limit.")

LEVEL_WARN = "warn"
LEVEL_ALERT = "alert"
LEVEL_RECOVERY = "recovery"
#: Not a message level: the pool was full and nobody waited, so the minute is logged, not sent.
LEVEL_NOTE = "note"

#: Default ``thresholds.Pool`` values; a config block overrides them.
DEFAULT_WARN_MINUTES = 3
DEFAULT_ALERT_WAIT_MS = 5000
#: The two config keys that decide a pool message, spelled as the operator writes them.
ALERT_THRESHOLD_KEY = "thresholds.Pool.alert_wait_ms"
WARN_THRESHOLD_KEY = "thresholds.Pool.warn_minutes"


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
    """The connections one node may hold in total: the ceiling less the reserve, split by nodes.

    Every node draws from the same ceiling, so all of a node's pools together may not ask for
    more than this. ``0`` means the ceiling is unknown and no budget can be named.
    """
    try:
        limit = int(ceiling)
        nodes = max(1, int(node_count or 1))
    except (TypeError, ValueError):
        return 0
    if limit <= 0:
        return 0
    return max(1, (limit - CONNECTIONS_RESERVED) // nodes)


@dataclass(frozen=True)
class NodePools:
    """The pools a node runs BESIDE its async pool, at the sizes it is configured with.

    ``SyncPool`` always exists, ``ClusterPool`` only on a federated node and the webservice's pool
    only in the process that runs it — a zero size is a pool that does not run there. ``SyncPool``
    left to ``for_pool_max`` is DERIVED from ``database.pool_max`` (``max(2, min(10, pool_max))``);
    ``ClusterPool`` is never derived, because main.yaml's ``database.pool_max`` IS its size, so the
    caller names it. The webservice's pool is 8 unless its own configuration says otherwise.
    """

    sync: int = DEFAULT_POOL_MAX_SYNC
    cluster: int = 0
    web: int = DEFAULT_POOL_MAX_WEB

    @classmethod
    def for_pool_max(cls, pool_max: Any, sync: Any = None, cluster: Any = 0,
                     web: int = DEFAULT_POOL_MAX_WEB) -> "NodePools":
        """The node's pools for an async pool *pool_max* wide; an unset sync size is derived from it."""
        return cls(sync=derived_pool_max_sync(pool_max) if sync is None else int(sync),
                   cluster=0 if cluster is None else int(cluster),
                   web=web)

    def items(self) -> tuple[tuple[str, int], ...]:
        """Every other pool that holds at least one connection, as ``(name, max_size)``."""
        return tuple((name, size) for name, size in (("SyncPool", self.sync),
                                                     ("ClusterPool", self.cluster),
                                                     ("WebServicePool", self.web))
                     if int(size) > 0)

    def total(self) -> int:
        """The connections the node's other pools may hold between them."""
        return sum(int(size) for _, size in self.items())

    def sentence(self) -> str:
        """The sum in the operator's terms: ``SyncPool 10 + WebServicePool 8``."""
        return " + ".join(f"{name} {int(size)}" for name, size in self.items())


@dataclass(frozen=True)
class NodeBudget:
    """One node's share of the ceiling, and what its other pools leave of that share."""

    ceiling: int
    node_count: int | None
    budget: int
    pools: NodePools

    @property
    def offer(self) -> int:
        """The most ``database.pool_max`` may hold; ``0`` or less when the other pools fill it."""
        return self.budget - self.pools.total()


def node_budget(ceiling: int, node_count: Any = 1, pools: NodePools | None = None,
                pool_max: Any = None, sync: Any = None,
                cluster: Any = None) -> NodeBudget:
    """One node's share of *ceiling* and the async pool's part of it.

    The share is the ceiling less the reserve, divided by the nodes; the async pool gets what the
    node's other pools leave of that share. Without explicit *pools*, they are the node's pools for
    an async pool *pool_max* wide, so an unset ``pool_max_sync`` is summed at the size the node
    derives rather than at the ceiling constant; *cluster* names the cluster block's own
    ``database.pool_max`` and is counted only when it is given, because the cluster pool exists only
    on a federated node. A node count that cannot be read answers the whole ceiling's spare — nobody
    may claim more than that — and names no node count.
    """
    if pools is None:
        # A cluster pool exists only on a federated node, so it is counted only when named.
        pools = (NodePools.for_pool_max(pool_max, sync=sync,
                                        cluster=0 if cluster is None else cluster)
                 if pool_max is not None else NodePools())
    return NodeBudget(ceiling=int(ceiling or 0), node_count=_nodes_known(node_count),
                      budget=per_node_budget(ceiling, node_count or 1),
                      pools=pools)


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


def _pool_sum(share: NodeBudget) -> str:
    """The term the reader can reproduce: ``the node's pools (SyncPool 10 + WebServicePool 8)``."""
    others = share.pools.sentence()
    if not others:
        return ""
    return f"the node's pools ({others})"


def _ceiling_share(share: NodeBudget, source: str) -> str:
    """How the ceiling is divided, and the sum the async pool's part of it is based on.

    A known node count states it and names one node's budget; an unreadable count keeps the same
    sentence without a number. Either way the sum the budget was reduced by is printed, because a
    number the reader cannot reproduce is a number they cannot check.
    """
    provenance = _ceiling_short(source)
    summed = _pool_sum(share)
    accounted = (f", and {summed} already hold {share.pools.total()}" if summed else "")
    if share.node_count is None:
        return (f"the nodes share the {share.ceiling} connections{provenance} and "
                f"{CONNECTIONS_RESERVED} are kept free for psql and admin, so no single pool may "
                f"hold more than {share.budget}{accounted}")
    return (f"{share.ceiling} connections{provenance} are shared by {share.node_count} "
            f"{'node' if share.node_count == 1 else 'nodes'}, so one node may hold {share.budget} "
            f"({CONNECTIONS_RESERVED} kept free for psql and admin){accounted}")


def _shrink_clause(pools: NodePools) -> str:
    """Which keys shrink the pools that hold the node's budget, with their current sizes."""
    return " and ".join(f"{POOL_KEYS[name]} ({int(size)})" for name, size in pools.items())


def _no_room_action(share: NodeBudget, source: str, pool_name: str | None = None) -> str:
    """The edit when the node's other pools alone fill its share: never a bigger pool."""
    label = _raise_label(pool_name)
    return (f"{label} has no room: {_ceiling_share(share, source)}. "
            f"Shrink {_shrink_clause(share.pools)} first.")


def raise_pool_action(pool_max: int | None, *, ceiling: int = 0,
                      source: str = CEILING_MAX_CONNECTIONS, node_count: Any = 1,
                      pools: NodePools | None = None,
                      pool_name: str | None = "AsyncPool") -> str:
    """The edit for a pool smaller than its load, sized to the connections actually left over.

    ``pool_max`` is the pool's current size. The ceiling, the number of nodes sharing it and the
    pools each node already runs decide the largest honest async pool: a raise is offered only
    while its value still fits what those pools leave. When they leave nothing, the edit says so
    and sends the operator to shrink them — a bigger async pool cannot fit. The edit names the
    file that actually sizes *pool_name*; an unknown pool gets a generic instruction and never
    ``nodes.yaml`` by default.
    """
    lead = _edit_lead(pool_name)
    if lead is None:
        return _unknown_pool_action(pool_name, pool_max)
    share = node_budget(ceiling, node_count, pools)
    if pool_max and share.budget:
        if share.offer <= 0:
            return _no_room_action(share, source, pool_name)
        if share.offer >= pool_max * 2:
            return f"{lead}: {pool_max} -> {pool_max * 2}."
        return (f"{lead}: {pool_max} -> {share.offer}. {_ceiling_share(share, source)}: a bigger "
                f"pool needs a bigger connection limit.")
    if pool_max:
        return (f"{lead}: {pool_max} -> {pool_max * 2}, once the database's connection limit "
                f"allows it.")
    if share.budget:
        if share.offer <= 0:
            return _no_room_action(share, source, pool_name)
        return f"{lead} to {share.offer} or less. {_ceiling_share(share, source)}."
    return f"{lead} to a bigger value"


def slow_action(pool_max: int | None, pool_name: str | None = "AsyncPool") -> str:
    """The edit for slow queries: a bigger pool only buys headroom, the queries are the problem."""
    lead = _edit_lead(pool_name)
    head = ("nothing in the pool's size is wrong. If it repeats at the same time every day it is a "
            "scheduled job; ")
    if lead is None:
        return head + _unknown_pool_action(pool_name, pool_max).rstrip(".")
    if pool_max:
        return head + f"raising {lead} {pool_max} -> {pool_max * 2} only buys headroom."
    return head + f"raising {lead} only buys headroom."


def no_wait_action(pool_max: int | None, pool_name: str | None = "AsyncPool") -> str:
    """The advice for a pool that was full and delayed nobody: nothing to fix, a size to consider.

    A pool whose connections all come back in under a millisecond is at a healthy maximum, so the
    edit is offered as a choice for a growing load, never as a fix for a fault.
    """
    lead = _edit_lead(pool_name)
    if lead is None:
        return (f"nothing needs to change now: no request had to wait for a connection. "
                f"{_unknown_pool_action(pool_name, pool_max)}")
    if pool_max:
        edit = f"if you expect this load to grow, {lead}: {pool_max} -> {pool_max * 2}"
    else:
        edit = f"if you expect this load to grow, {lead}"
    return f"nothing needs to change now: no request waited for a connection. {edit}."


@dataclass(frozen=True)
class Verdict:
    """What is wrong with one pool, in the operator's words, and the one edit that fixes it."""

    cause: str
    happened: str
    action: str
    facts: tuple[str, ...] = ()
    instruction: bool = True

    def render(self, pool: str | None = None, node: str | None = None,
               observed: str | None = None) -> str:
        """Two lines: what happened (with its numbers and facts), then the second line.

        The second line is ``Do this: <edit>`` when the verdict carries an instruction, and the
        action's own closing sentence when it does not (a recovery). *pool* and *node* close the
        first line and fill the node into the edit; *observed* is the pool's own measurement and
        leads the first line, so the numbers in the operator's own pool are the subject and the
        server-wide figure in *facts* is only its context. Both are optional so a caller that only
        logs the verdict still gets a complete sentence and its second line.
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
        body = " \u2014 ".join(segments)
        return f"{body}\n{self.instruction_line(node)}"

    def instruction_line(self, node: str | None = None) -> str:
        """The complete second line: ``Do this: <edit>``, or the action's own closing sentence."""
        action = self.action.replace(NODE_PLACEHOLDER, node or "this node")
        return f"Do this: {action}" if self.instruction else action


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
    burst_noted: bool = False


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
    raised. A role's own limit arrives under the same SQLSTATE with different text — ``too many
    connections for role "<name>"`` — and that limit is the database USER's, not the server's, so
    the sentence names it and the edit is to shrink the node's pools. Any other connect error
    leaves the server unassessed and unreachable.
    """
    sqlstate = _text(getattr(exc, "sqlstate", None))
    reason = _short(exc, 160) or exc.__class__.__name__
    lowered = reason.lower()
    if "too many connections for role" in lowered:
        return Verdict(
            CAUSE_OUT_OF_CONNECTIONS,
            "The database refused the connection because your database user's own connection "
            "limit is used up: the ROLE ran out of connections, not the server",
            ACTION_ROLE_OUT_OF_CONNECTIONS,
            (f"the server said: {reason}",))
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
                  pool_max: int | None = None,
                  pool_name: str | None = "AsyncPool") -> Verdict | None:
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
        slow_action(pool_max, pool_name),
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
                  pools: NodePools | None,
                  pool_name: str | None = "AsyncPool") -> str:
    """The half of an action that resizes the pool: the value to set and why that value."""
    target = _pool_target(pool_name)
    if target is None:
        return _unknown_pool_action(pool_name, pool_max).rstrip(".")
    file, key, needs_node = target
    edit = f"{file} > {NODE_PLACEHOLDER} > {key}" if needs_node else f"{file} > {key}"
    share = node_budget(ceiling, node_count, pools)
    if not share.budget:
        when = f" (currently {pool_max})" if pool_max else ""
        return f"lower {edit} to one node's share of the ceiling{when}"
    if share.offer <= 0:
        return (f"there is no {key} value that fits, because "
                f"{_ceiling_share(share, source)}. Shrink {_shrink_clause(share.pools)} first")
    if pool_max and share.offer < pool_max:
        text = f"lower {edit}: {pool_max} -> {share.offer}"
    elif pool_max:
        text = f"keep {edit} at {pool_max}"
    else:
        text = f"set {edit} to {share.offer} or less"
    return f"{text}, because {_ceiling_share(share, source)}"


def _capacity_action(ceiling: int, source: str, pool_max: int | None,
                     node_count: Any, pools: NodePools | None = None,
                     pool_name: str | None = "AsyncPool") -> str:
    """The edit for a database with no slots left: raise the limit that is actually in force.

    Recommending ``max_connections`` to a role-limited owner is the advice that costs them their
    database, so the sentence names the source the ceiling came from and nothing else — a key the
    operator never set cannot be raised. The alternative is the same in every variant, carries the
    value that fits what the node's other pools leave, and warns that a bigger pool makes it worse.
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
                          pools=pools, pool_name=pool_name)
    return f"{raise_part}or {lower}. A bigger bot pool makes this worse."


def _capacity(sessions: list[Any], *, max_connections: int | None,
              pool_max: int | None, role_limit: int | None = None,
              connection_ceiling: int | None = None, node_count: int = 1,
              other_pools: NodePools | None = None,
              pool_name: str | None = "AsyncPool") -> Verdict:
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
            raise_pool_action(pool_max, ceiling=ceiling, source=source, node_count=node_count,
                              pools=other_pools, pool_name=pool_name),
            facts)
    return Verdict(
        CAUSE_AT_CAPACITY,
        f"The database is nearly out of connection slots: {used} of {ceiling_text} connections "
        "are in use, so the pool has no room to grow",
        _capacity_action(ceiling, source, pool_max, node_count, other_pools, pool_name))


def interpret_activity(rows: Iterable[Any], *, now: datetime, max_connections: int | None,
                       pool_name: str, pool_max: int | None = None,
                       exclude_pid: Any = None, role_limit: int | None = None,
                       connection_ceiling: int | None = None,
                       node_count: int = 1,
                       other_pools: NodePools | None = None) -> Verdict:
    """Read one ``pg_stat_activity`` snapshot and name the cause, in priority order.

    *rows* are mappings (or objects) carrying ``pid``, ``state``, ``query``, ``query_start``,
    ``state_change``, ``xact_start``, ``wait_event_type``, ``wait_event`` and ``blocking_pids``
    (``pg_blocking_pids(pid)``, filled by the caller's own query). *exclude_pid* drops the
    diagnostic's own session when the caller did not already filter it out.

    The comparison runs against the ceiling that actually applies — see :func:`resolve_ceiling` —
    and the advice is a per-node budget, because every pool of every node draws from the same
    connections: *role_limit* is the session's ``rolconnlimit``, *connection_ceiling* the operator's
    override, *node_count* how many nodes share the database, and *other_pools* the pools this node
    runs beside its async pool (their sizes are what the budget is reduced by).
    """
    sessions = [row for row in rows if _pid(row) != exclude_pid]
    for verdict in (_leaked_transaction(sessions, now),
                    _slow_queries(sessions, now, pool_max, pool_name),
                    _lock_chain(sessions, now)):
        if verdict is not None:
            return verdict
    return _capacity(sessions, max_connections=max_connections, pool_max=pool_max,
                     role_limit=role_limit, connection_ceiling=connection_ceiling,
                     node_count=node_count, other_pools=other_pools, pool_name=pool_name)


def should_warn(state: PoolState, *, available: int, wait_ms: float, minutes_zeroed: int,
                queued: int | None = None,
                pool_timeout: bool = False) -> tuple[str | None, bool]:
    """Decide whether this minute earns a message, and whether the incident is over.

    Returns ``(level, rearm)``. ``level`` is one of ``LEVEL_WARN``, ``LEVEL_ALERT``,
    ``LEVEL_RECOVERY``, ``LEVEL_NOTE`` or ``None``; ``rearm`` says the pool has recovered for
    ``warn_minutes`` and a new incident may be reported. ``minutes_zeroed`` is the caller's count of
    consecutive minutes at zero available connections; ``state`` is mutated as the incident evolves
    so one message is sent per incident, re-armed only after ``warn_minutes`` of recovery.

    ``wait_ms`` is the minute's total wait and ``queued`` the requests that had to wait; the alert
    compares their mean (``wait_ms / queued``) with ``alert_wait_ms``. A burst whose mean stays
    below the per-request threshold is reported once as ``LEVEL_NOTE`` (logged at DEBUG, never
    pushed): the
    total can be large only because many requests each waited a few milliseconds. A full pool is
    not by itself a fault: ``LEVEL_WARN`` needs one of the empty minutes in which a caller waited.
    A pool that stays full without delaying anybody is ``LEVEL_NOTE``, once per incident, and its
    numbers are logged rather than pushed.
    """
    queued_count = _queued_count(wait_ms, queued)
    average_wait = mean_wait_ms(wait_ms, queued_count)
    escalating = (queued_count > 0 and average_wait > state.alert_wait_ms) or pool_timeout
    if escalating:
        if state.warned and state.level == LEVEL_ALERT:
            return None, False
        state.warned = True
        state.level = LEVEL_ALERT
        state.recovered = 0
        state.burst_noted = True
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
    # the pool has connections at the sampling instant: a queued burst is reported once as a note
    if queued_count > 0 and wait_ms > 0 and not state.warned:
        if not state.burst_noted:
            state.burst_noted = True
            return LEVEL_NOTE, False
    elif queued_count == 0 or wait_ms <= 0:
        state.burst_noted = False
    state.waited = False
    if not state.warned:
        return None, False
    state.recovered += 1
    if state.recovered >= state.warn_minutes:
        state.warned = False
        state.level = None
        state.recovered = 0
        state.noted = False
        state.burst_noted = False
        return LEVEL_RECOVERY, True
    return None, False


def level_trigger(level: str, *, warn_minutes: int = DEFAULT_WARN_MINUTES,
                  alert_wait_ms: int = DEFAULT_ALERT_WAIT_MS) -> str:
    """The config key that fired, with the value in force: ``thresholds.Pool.warn_minutes (3)``.

    Empty for a level with no threshold of its own: a recovery closes an incident and a note
    reports a pool nobody waited on, so neither is a threshold being crossed.
    """
    if level == LEVEL_ALERT:
        return f"{ALERT_THRESHOLD_KEY} ({alert_wait_ms})"
    if level == LEVEL_WARN:
        return f"{WARN_THRESHOLD_KEY} ({warn_minutes})"
    return ""


def level_duration(level: str, warn_minutes: int = DEFAULT_WARN_MINUTES) -> str:
    """How long the rule had to hold: one sample for an alert, a dwell for a warning.

    An alert is earned by the FIRST minute whose mean wait per queued request passes
    ``alert_wait_ms``, so its duration names that single minute and no wording may suggest several
    minutes were needed. A warning is earned only by ``warn_minutes`` consecutive empty minutes, so
    it states that dwell.
    """
    if level == LEVEL_ALERT:
        return "the last minute"
    if level == LEVEL_WARN:
        return f"{warn_minutes} consecutive minutes"
    return "this incident"


def level_reason(level: str, *, wait_ms: float = 0, queued: int | None = None,
                 pool_timeout: bool = False,
                 warn_minutes: int = DEFAULT_WARN_MINUTES,
                 alert_wait_ms: int = DEFAULT_ALERT_WAIT_MS) -> str:
    """The rule that fired, in one clause: its measurement and the threshold that was crossed.

    ``wait_ms`` is the minute's total wait and ``queued`` the requests that had to wait; the
    reported quantity is their mean per queued request, because ``alert_wait_ms`` is a per-request
    threshold. An alert names one sample — the minute whose mean wait passed ``alert_wait_ms``, or
    a request that gave up waiting outright, which alerts with no wait at all. A warning names its
    dwell. A level whose rule did not fire returns an empty clause: naming a threshold that never
    applied is worse than naming none.
    """
    queued_count = _queued_count(wait_ms, queued)
    average_wait = mean_wait_ms(wait_ms, queued_count)
    if level == LEVEL_ALERT:
        if queued_count > 0 and average_wait > alert_wait_ms:
            return (f"mean wait {int(round(average_wait))} ms per queued request in the last "
                    f"minute, above {ALERT_THRESHOLD_KEY} ({alert_wait_ms})")
        if pool_timeout:
            return ("a request gave up waiting for a connection: the pool timed out, which "
                    "alerts without any wait")
        return ""
    if level == LEVEL_WARN:
        if queued_count > 0 and average_wait > 0:
            return (f"for {warn_minutes} consecutive minutes ({WARN_THRESHOLD_KEY}), "
                    f"mean wait {int(round(average_wait))} ms per queued request")
        return f"for {warn_minutes} consecutive minutes ({WARN_THRESHOLD_KEY})"
    return ""

