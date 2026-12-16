"""Install-wide configuration health: one verdict per check, in the operator's words.

The checks are PURE. ``NodeDatabase`` is what ``nodes.yaml`` says about a node, ``NodeStats`` is
what ``nodestats`` says about it; a check turns those two into a :class:`Finding` and never opens a
connection. The one exception is :func:`gather`, which reads those two inputs (one short-lived
connection for the whole report) and hands them to the checks — so every wording pin runs with no
database at all.

A sentence states what was measured and its window ("last 10 minutes", "last hour", "checked
now"); every WARN and every FAIL ends with ``Do this:`` and the exact file, key and value to set,
in the same voice the pool warnings use. A check that cannot be evaluated answers UNKNOWN with the
reason — never PASS.

Order is worst first: :func:`render_fields` emits failures, then warnings, then the checks that
could not run, and collapses every PASS into one summary field, so the first field of the report is
whatever the reader has to fix.
"""
from __future__ import annotations

import os

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse

import discord

from core import utils
from core.const import DEFAULT_TAG, DEFAULT_POOL_MAX_SYNC

__all__ = [
    "Finding",
    "Field",
    "NodeDatabase",
    "NodeStats",
    "CheckSpec",
    "CHECKS",
    "STATUS_PASS",
    "STATUS_WARN",
    "STATUS_FAIL",
    "STATUS_UNKNOWN",
    "PASS_SUMMARY",
    "PASS_NOTE",
    "TITLE_CONNECTIONS",
    "TITLE_REACHABLE",
    "TITLE_FEDERATION",
    "connection_headroom",
    "pool_sanity",
    "reachable",
    "reachability",
    "pool_coverage",
    "migration_state",
    "executor_state",
    "federation",
    "expected_pools",
    "declared_versions",
    "render_fields",
    "build_embed",
    "discord_section",
    "gather",
    "read_node_blocks",
    "node_database",
    "read_webservice_pool_max",
]

STATUS_PASS = "pass"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"
STATUS_UNKNOWN = "unknown"

#: Short field names. ``ELEVATED``-style constants keep the pins and the embed in one spelling.
TITLE_CONNECTIONS = "Connection headroom"
TITLE_REACHABLE = "Database reachable"
TITLE_FEDERATION = "Federation"

#: At or above this share of the database's ``max_connections`` the pools leave no headroom.
CAPACITY_SHARE = 0.70
#: The ServiceBus watchdog, in seconds: a database stall has to time out below it.
WATCHDOG_SECONDS = 60.0
#: The accepted ``pool_timeout`` range (``schemas/nodes_schema.yaml`` / ``NodeImpl``).
POOL_TIMEOUT_RANGE = (15.0, 45.0)
#: The ``pool_timeout`` in force when the node does not set one.
POOL_TIMEOUT_DEFAULT = 20.0
#: ``NodeImpl.init_db``'s fallbacks for a node whose ``database`` block omits the sizes.
POOL_MIN_DEFAULT = 10
POOL_MAX_DEFAULT = 20
#: The two pools every node runs beside its async pool, at the sizes the schema defaults to. The
#: cluster pool is sized by main.yaml's own ``database.pool_max``, so it shares ``POOL_MAX_DEFAULT``.
POOL_SYNC_DEFAULT = DEFAULT_POOL_MAX_SYNC
#: The webservice's own pool at the size its schema defaults to.
POOL_WEB_DEFAULT = 8

#: A pool counts as visible when one ``nodestats`` row is younger than this.
COVERAGE_MINUTES = 10
#: One request wait at or above this is a stall in the making, not jitter.
WAIT_MS_THRESHOLD = 1000
#: Rows over the threshold in the last hour before the default executor is named the cause.
WAIT_ROWS = 3
#: The plugins whose recorded schema version this check compares against the code.
CHECKED_PLUGINS = ("admin", "monitoring")
#: The pools every node holds; ``ClusterPool`` joins them when the node has its own cluster DB.
BASE_POOLS = ("SyncPool", "AsyncPool")
#: The field a group separator uses, so a ruler never reads as a finding.
RULER_VALUE = "_ _"
#: The one sentence a summary field carries when every check passed.
PASS_SUMMARY = "No configuration problem was found."
#: The value of the pass group when a failure, warning or unknown sits above it.
PASS_NOTE = "These checks ran without findings."

MAX_CONNECTIONS_SQL = "SELECT current_setting('max_connections')::int AS max_connections"
COVERAGE_SQL = """
    SELECT node, pool,
           EXTRACT(EPOCH FROM ((NOW() AT TIME ZONE 'utc') - MAX(time))) / 60 AS minutes_ago
    FROM nodestats
    WHERE time >= (NOW() AT TIME ZONE 'utc') - interval '10 minutes'
    GROUP BY node, pool
"""
WAITS_SQL = """
    SELECT node, requests_wait_ms
    FROM nodestats
    WHERE pool = 'AsyncPool'
      AND time >= (NOW() AT TIME ZONE 'utc') - interval '1 hour'
"""
VERSIONS_SQL = "SELECT plugin, version FROM plugins"

#: The connect timeout of the report's one short-lived connection.
CONNECT_TIMEOUT = 5


@dataclass(frozen=True)
class Finding:
    """One check's verdict: what was looked at, and the sentence the operator reads."""

    status: str
    title: str
    sentence: str


@dataclass(frozen=True)
class Field:
    """One embed field, in the shape ``discord.Embed.add_field`` takes."""

    name: str
    value: str
    inline: bool = False


@dataclass(frozen=True)
class NodeDatabase:
    """What ``nodes.yaml`` says about one node's database, with the code's fallbacks applied.

    ``pool_timeout`` is the RAW value from the file (``None`` when the node sets none), because the
    check judges what an operator typed, not the value the engine clamps it to. ``federated`` says
    whether this node's ``database.url`` points at another database than the cluster's. The three
    other sizes are the pools that node runs beside its async pool: ``SyncPool`` from the node's
    block, ``ClusterPool`` (federated only) from main.yaml's block and the webservice's own pool.
    """

    node: str
    pool_min: int = POOL_MIN_DEFAULT
    pool_max: int = POOL_MAX_DEFAULT
    pool_timeout: float | None = None
    executor_threads: int | None = None
    federated: bool = False
    pool_max_sync: int = POOL_SYNC_DEFAULT
    cluster_pool_max: int = POOL_MAX_DEFAULT
    web_pool_max: int = POOL_WEB_DEFAULT

    @property
    def pools(self):
        """The pools this node runs beside ``database.pool_max``, as ``poolhealth.NodePools``."""
        from services.monitoring import poolhealth

        return poolhealth.NodePools(sync=self.pool_max_sync,
                                    cluster=self.cluster_pool_max if self.federated else 0,
                                    web=self.web_pool_max)

    def async_total(self) -> int:
        """Every connection this node's pools may hold between them."""
        return int(self.pool_max) + self.pools.total()


@dataclass(frozen=True)
class NodeStats:
    """What ``nodestats`` says about one node.

    ``pools`` maps a pool name to the age of its newest row in minutes, and only carries the pools
    that wrote inside the coverage window. ``waits`` are the ``requests_wait_ms`` values of the
    node's AsyncPool over the last hour, one per written minute.
    """

    pools: Mapping[str, float] = field(default_factory=dict)
    waits: tuple[int, ...] = ()


EMPTY_STATS = NodeStats()


@dataclass(frozen=True)
class CheckSpec:
    """A check, the scenario that shows its worst sentence, and the window it states.

    ``window`` is the phrase the sentences carry when they measured something over time; a check
    that only compares configuration states ``None``. The wording pin drives every entry, so a new
    check cannot ship without its instruction.
    """

    name: str
    sample: Callable[[], list[Finding]]
    window: str | None = None


# --------------------------------------------------------------------------- the checks

def connection_headroom(nodes: Sequence[NodeDatabase], max_connections: int | None,
                        reason: str | None = None) -> Finding:
    """Every pool of every node against the connections the server hands out.

    A node does not hold one pool: its async pool is joined by ``SyncPool``, ``ClusterPool`` on a
    federated node and the webservice's own pool, and all of them draw from the same ceiling. The
    sum therefore counts every one of them, and the edit is what a single node's share leaves after
    those pools — the same arithmetic the pool diagnosis uses.
    """
    from services.monitoring import poolhealth

    if not nodes:
        return Finding(STATUS_UNKNOWN, TITLE_CONNECTIONS,
                       "nodes.yaml lists no node, so there is nothing to compare with the database.")
    if not max_connections:
        detail = f": {reason}" if reason else ""
        return Finding(STATUS_UNKNOWN, TITLE_CONNECTIONS,
                       f"max_connections could not be read from the database (checked now){detail}, "
                       f"so the pools cannot be compared against it.")
    ceiling = int(max_connections)
    totals = [(node, node.async_total()) for node in nodes]
    total = sum(value for _, value in totals)
    share = total / ceiling
    percent = f"{share * 100:.0f} %"
    biggest, per_node = max(totals, key=lambda item: item[1])
    summed = biggest.pools.sentence()
    sum_text = (f"AsyncPool {biggest.pool_max} + {summed} = {per_node} per node" if summed
                else f"AsyncPool {biggest.pool_max} = {per_node} per node")
    counted = f"{len(nodes)} node{'s' if len(nodes) == 1 else 's'}' pools"
    if share < CAPACITY_SHARE:
        return Finding(STATUS_PASS, TITLE_CONNECTIONS,
                       f"The {counted} ({sum_text}) ask for {total} of the "
                       f"{ceiling} connections the database allows ({percent}), which leaves the "
                       f"server its headroom.")
    share_per_node = poolhealth.node_budget(ceiling, len(nodes), biggest.pools)
    wanted = int(-(-total // CAPACITY_SHARE))
    other_connections = biggest.async_total() - int(biggest.pool_max)
    if share_per_node.offer > 0:
        edit = (f"in nodes.yaml set {biggest.node} > database.pool_max: {biggest.pool_max} -> "
                f"{share_per_node.offer} (all {len(nodes)} nodes then ask for "
                f"{(other_connections + share_per_node.offer) * len(nodes)})")
    else:
        edit = (f"the pools that already run ({summed}) fill one node's share of "
                f"{share_per_node.budget}: shrink them with "
                + " and ".join(f"{key} ({int(size)})"
                               for key, size in _pool_keys(biggest.pools, biggest.node)))
    return Finding(
        STATUS_WARN, TITLE_CONNECTIONS,
        f"The {counted} ({sum_text}) ask for {total} of the {ceiling} connections "
        f"the database allows ({percent}), which leaves no room for another client.\nDo this: "
        f"{edit}, or raise max_connections in your Postgres configuration to at least {wanted} "
        f"and restart the database service.")


def _pool_keys(pools, node: str) -> list[tuple[str, int]]:
    """The config keys that shrink *pools* on *node*, each with the size it currently sets."""
    from services.monitoring import poolhealth

    return [(poolhealth.POOL_KEYS[name].replace(poolhealth.NODE_PLACEHOLDER, node), size)
            for name, size in pools.items()]


def pool_sanity(node: NodeDatabase) -> Finding:
    """``pool_min`` against ``pool_max``, and the acquisition wait against the ServiceBus watchdog."""
    if node.pool_min > node.pool_max:
        return Finding(
            STATUS_FAIL, f"Pool sanity — {node.node}",
            f"pool_min {node.pool_min} is larger than pool_max {node.pool_max} on node {node.node}, "
            f"so the pool asks for connections it can never open.\nDo this: in nodes.yaml set "
            f"{node.node} > database.pool_min: {node.pool_min} -> {node.pool_max}, or raise "
            f"database.pool_max above {node.pool_min}.")
    if node.pool_timeout is not None and node.pool_timeout >= WATCHDOG_SECONDS:
        return Finding(
            STATUS_WARN, f"Pool sanity — {node.node}",
            f"pool_timeout {node.pool_timeout:g} s on node {node.node} is at or above the "
            f"{WATCHDOG_SECONDS:g} s ServiceBus watchdog, so a stalled database is reported as a "
            f"hung event listener.\nDo this: in nodes.yaml set {node.node} > pool_timeout: "
            f"{node.pool_timeout:g} -> {POOL_TIMEOUT_DEFAULT:g} (the accepted range is "
            f"{POOL_TIMEOUT_RANGE[0]:g} to {POOL_TIMEOUT_RANGE[1]:g} s).")
    if node.pool_timeout is None:
        return Finding(STATUS_PASS, f"Pool sanity — {node.node}",
                       f"pool_min {node.pool_min} is at most pool_max {node.pool_max} on node "
                       f"{node.node}, and pool_timeout is unset, so the default "
                       f"{POOL_TIMEOUT_DEFAULT:g} s applies.")
    return Finding(STATUS_PASS, f"Pool sanity — {node.node}",
                   f"pool_min {node.pool_min} is at most pool_max {node.pool_max} on node "
                   f"{node.node}, and pool_timeout {node.pool_timeout:g} s stays below the "
                   f"{WATCHDOG_SECONDS:g} s ServiceBus watchdog.")


def reachable() -> Finding:
    """The verdict for a database that answered one short-lived connection."""
    return Finding(STATUS_PASS, TITLE_REACHABLE,
                   "The database answered one short-lived connection (checked now, not taken from "
                   "a pool).")


def reachability(exc: BaseException | None, unavailable: BaseException | None = None) -> Finding:
    """The verdict for the one connection check: answered, or the reason it did not run."""
    if unavailable is not None:
        return Finding(STATUS_UNKNOWN, TITLE_REACHABLE,
                       f"The database URL of this node could not be read (checked now): "
                       f"{_reason(unavailable)}, so no connection could be opened.")
    if exc is None:
        return reachable()
    from services.monitoring import poolhealth

    verdict = poolhealth.classify_connect_error(exc)
    return Finding(STATUS_FAIL, TITLE_REACHABLE,
                   f"The one short-lived connection checked now failed. {verdict.render()}")


def pool_coverage(node: NodeDatabase, expected: Sequence[str],
                  stats: NodeStats | None = EMPTY_STATS,
                  reason: str | None = None) -> list[Finding]:
    """Every pool the node holds has written a ``nodestats`` row in the last ten minutes.

    *stats* is ``None`` when ``nodestats`` could not be read at all: that is an UNKNOWN with the
    reason, never the WARN a pool earns for writing nothing.
    """
    if stats is None:
        detail = f": {reason}" if reason else ""
        return [Finding(
            STATUS_UNKNOWN, f"Pool writer — {node.node}",
            f"nodestats could not be read (checked now){detail}, so the pools of node {node.node} "
            f"cannot be judged.")]
    written = [name for name in expected if name in stats.pools]
    missing = [name for name in expected if name not in stats.pools]
    findings = [
        Finding(
            STATUS_WARN, f"Pool writer — {name} on {node.node}",
            f"The {name} pool on node {node.node} wrote no nodestats row in the last "
            f"{COVERAGE_MINUTES} minutes, so monitoring cannot see that pool.\nDo this: check that "
            f"the bot's monitoring service runs on {node.node}; a pool that never writes has no "
            f"other symptom in nodes.yaml.")
        for name in missing
    ]
    if not missing:
        findings.append(Finding(
            STATUS_PASS, f"Pool writer — {node.node}",
            f"Every pool on node {node.node} wrote a nodestats row in the last "
            f"{COVERAGE_MINUTES} minutes ({', '.join(written)})."))
    return findings or [Finding(
        STATUS_UNKNOWN, f"Pool writer — {node.node}",
        f"No pool of node {node.node} was expected and none was seen in the last "
        f"{COVERAGE_MINUTES} minutes, so its coverage cannot be judged.")]


def migration_state(records: Mapping[str, str | None] | None, declared: Mapping[str, str | None],
                    node: str, reason: str | None = None) -> list[Finding]:
    """Every checked plugin's recorded schema version against the version its code ships.

    *records* is ``None`` when the ``plugins`` table could not be read: that is an UNKNOWN per
    plugin with the reason, never the FAIL a stale row earns.
    """
    findings: list[Finding] = []
    detail = f": {reason}" if reason else ""
    for plugin in CHECKED_PLUGINS:
        code = declared.get(plugin)
        recorded = None if records is None else records.get(plugin)
        if records is None:
            findings.append(Finding(
                STATUS_UNKNOWN, f"Schema — {plugin}",
                f"plugins.version could not be read (checked now){detail}, so the migration state "
                f"of the {plugin} plugin is unknown."))
            continue
        if not code:
            findings.append(Finding(
                STATUS_UNKNOWN, f"Schema — {plugin}",
                f"The version the code ships for the {plugin} plugin could not be read (checked "
                f"now), so its migration state is unknown."))
            continue
        if not recorded:
            findings.append(Finding(
                STATUS_UNKNOWN, f"Schema — {plugin}",
                f"No version is recorded for the {plugin} plugin in the database (checked now), so "
                f"whether its migration ran cannot be read."))
            continue
        if _version_key(recorded) < _version_key(code):
            findings.append(Finding(
                STATUS_FAIL, f"Schema — {plugin}",
                f"The {plugin} plugin's tables are at version {recorded} but the code ships {code}, "
                f"so a migration has not run and its tables miss the shipped changes.\nDo this: "
                f"restart the bot on node {node}; every plugin migrates its own tables at startup."))
            continue
        findings.append(Finding(
            STATUS_PASS, f"Schema — {plugin}",
            f"The {plugin} plugin's recorded schema version {recorded} matches the code's {code} "
            f"(checked now)."))
    return findings


def executor_state(node: NodeDatabase, stats: NodeStats | None = EMPTY_STATS,
                   suggested: int = 8, reason: str | None = None) -> Finding:
    """``executor_threads`` unset while the last hour of ``requests_wait_ms`` shows sustained waits."""
    if node.executor_threads is not None:
        return Finding(STATUS_PASS, f"executor_threads — {node.node}",
                       f"executor_threads is set to {node.executor_threads} on node {node.node}.")
    if stats is None:
        detail = f": {reason}" if reason else ""
        return Finding(STATUS_UNKNOWN, f"executor_threads — {node.node}",
                       f"nodestats could not be read (checked now){detail}, so the request waits of "
                       f"node {node.node} are unknown.")
    if not stats.waits:
        return Finding(STATUS_UNKNOWN, f"executor_threads — {node.node}",
                       f"No nodestats row was written on node {node.node} over the last hour, so "
                       f"its request waits are unknown: not enough data.")
    worst = max(stats.waits)
    slow = [wait for wait in stats.waits if wait >= WAIT_MS_THRESHOLD]
    if len(slow) < WAIT_ROWS:
        return Finding(STATUS_PASS, f"executor_threads — {node.node}",
                       f"executor_threads is unset on node {node.node}, and database requests "
                       f"waited at most {worst} ms over the last hour, so the interpreter's "
                       f"default executor is not the bottleneck.")
    return Finding(
        STATUS_WARN, f"executor_threads — {node.node}",
        f"executor_threads is unset on node {node.node}, and database requests waited up to "
        f"{max(slow)} ms in {len(slow)} of the {len(stats.waits)} written minutes of the last "
        f"hour.\nDo this: in nodes.yaml set {node.node} > database.executor_threads: {suggested}.")


def federation(nodes: Sequence[NodeDatabase]) -> Finding:
    """Whether the cluster database is a separate one, and how many pools that makes in total."""
    if not nodes:
        return Finding(STATUS_UNKNOWN, TITLE_FEDERATION,
                       "nodes.yaml lists no node, so the pool count could not be read (checked now).")
    total = sum(len(BASE_POOLS) + (1 if x.federated else 0) for x in nodes)
    separate = [x.node for x in nodes if x.federated]
    if separate:
        return Finding(
            STATUS_PASS, TITLE_FEDERATION,
            f"Federation detected: {total} pools configured across {len(nodes)} nodes "
            f"({', '.join(separate)} use a separate cluster database).")
    return Finding(STATUS_PASS, TITLE_FEDERATION,
                   f"No federation: one database serves all {total} pools of the {len(nodes)} "
                   f"nodes.")


def expected_pools(node: NodeDatabase, extra: Sequence[str] = ()) -> tuple[str, ...]:
    """The pools a node holds: the two every node has, the cluster pool when federated, plus *extra*."""
    pools = list(BASE_POOLS)
    if node.federated:
        pools.append("ClusterPool")
    pools.extend(name for name in extra if name not in pools)
    return tuple(pools)


# --------------------------------------------------------------------------- rendering

def render_fields(findings: Sequence[Finding], *, extra: Sequence[Field] = (),
                  extra_ruler: str | None = None) -> list[Field]:
    """The embed fields, worst first: failures, warnings, unknowns, the sections, the pass summary.

    The summary field states the all-clear verdict (:data:`PASS_SUMMARY`) only when no finding above
    it is a failure, a warning or an unknown; otherwise it carries :data:`PASS_NOTE`, so it never
    claims the configuration is fine while a problem is listed.
    """
    groups = ((STATUS_FAIL, "⚠️ Failures ⚠️"), (STATUS_WARN, "Warnings"),
              (STATUS_UNKNOWN, "Could not be checked"))
    fields: list[Field] = []
    for status, header in groups:
        items = [x for x in findings if x.status == status]
        if not items:
            continue
        if fields:
            fields.append(_ruler(header))
        fields.extend(Field(x.title, x.sentence) for x in items)
    passed = [x for x in findings if x.status == STATUS_PASS]
    all_clear = not any(x.status != STATUS_PASS for x in findings)
    summary = Field(f"{len(passed)} checks passed",
                    PASS_SUMMARY if all_clear else PASS_NOTE) if passed else None
    if summary is not None and all_clear:
        # nothing is wrong: the verdict is the first thing the reader sees, then the sections
        fields.append(summary)
        fields.extend(_section(extra, extra_ruler))
        return fields
    fields.extend(_section(extra, extra_ruler))
    if summary is not None:
        fields.append(_ruler("Passed"))
        fields.append(summary)
    return fields


def _section(extra: Sequence[Field], ruler: str | None) -> list[Field]:
    """*extra* behind its own ruler — the Discord section, appended after the configuration checks."""
    if not extra:
        return []
    return ([_ruler(ruler)] if ruler else []) + list(extra)


def build_embed(title: str, findings: Sequence[Finding], *,
                extra: Sequence[Field] = (), extra_ruler: str | None = None) -> discord.Embed:
    """The report embed: the same blue, ruler-separated shape ``/discord healthcheck`` renders.

    *extra* is a section of its own after the configuration checks (the Discord server's fields),
    and the pass summary stays the last field, so the ordering is worst first, sections, verdict.
    """
    embed = discord.Embed(colour=discord.Colour.blue())
    embed.title = title
    for item in render_fields(findings, extra=extra, extra_ruler=extra_ruler):
        embed.add_field(name=item.name, value=item.value, inline=item.inline)
    return embed


def _ruler(header: str) -> Field:
    return Field(utils.print_ruler(header=header), RULER_VALUE)


# --------------------------------------------------------------------------- the Discord section

def _import_discord_healthcheck() -> Callable[[Any, Any], Any]:
    """The Discord plugin's own checks — the ONE helper ``/discord healthcheck`` renders from."""
    from plugins.discord.commands import discord_healthcheck

    return discord_healthcheck


def discord_section(bot: Any) -> tuple[list[Field], Any]:
    """The Discord server's checks, appended to an install-wide report; and their view, if any."""
    try:
        helper = _import_discord_healthcheck()
    except ImportError:
        return [Field("Discord", "The Discord plugin is not installed, so its checks did not run.")], None
    try:
        guild = bot.guilds[0]
    except (AttributeError, IndexError):
        return [Field("Discord", "The bot is not in a Discord server, so its checks did not run.")], None
    checks = helper(bot, guild)
    return [Field(name, value, inline) for name, value, inline in checks.fields], checks.view


# --------------------------------------------------------------------------- reading the inputs

def read_node_blocks(config_dir: str | os.PathLike | None) -> dict[str, dict]:
    """``{node: block}`` from ``nodes.yaml``; ``{}`` when the file is missing or unreadable.

    The report states its UNKNOWN verdicts from an empty answer, so a broken file costs a sentence,
    never an exception inside a slash command.
    """
    path = Path(os.path.join(str(config_dir or ''), 'nodes.yaml'))
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return {}
    try:
        from ruamel.yaml import YAML

        data = YAML(typ='safe').load(text)
    except Exception:  # noqa: BLE001 - an unparsable file is "no blocks", reported as UNKNOWN
        return {}
    if not isinstance(data, Mapping):
        return {}
    return {str(name): dict(block) for name, block in data.items() if isinstance(block, Mapping)}


def node_database(name: str, block: Mapping[str, Any],
                  cluster_url: str | None = None,
                  web_pool_max: int = POOL_WEB_DEFAULT,
                  cluster_database: Mapping[str, Any] | None = None) -> NodeDatabase:
    """One node's ``NodeDatabase``: the sizes, the raw wait, and whether it is federated.

    ``SyncPool`` comes from the node's block; ``ClusterPool`` comes from the main.yaml database
    block passed as *cluster_database*, whose ``pool_max`` IS that pool's size.
    """
    database = block.get('database') if isinstance(block.get('database'), Mapping) else {}
    main = cluster_database if isinstance(cluster_database, Mapping) else {}
    return NodeDatabase(
        node=name,
        pool_min=_as_int(database.get('pool_min'), POOL_MIN_DEFAULT),
        pool_max=_as_int(database.get('pool_max'), POOL_MAX_DEFAULT),
        pool_timeout=_as_float(block.get('pool_timeout')),
        executor_threads=_as_int(database.get('executor_threads'), None),
        federated=bool(cluster_url) and _dbname(database.get('url')) != _dbname(cluster_url),
        pool_max_sync=_int_or(database.get('pool_max_sync'), POOL_SYNC_DEFAULT),
        cluster_pool_max=_int_or(main.get('pool_max'), POOL_MAX_DEFAULT),
        web_pool_max=web_pool_max)


def read_webservice_pool_max(config_dir: str | os.PathLike | None) -> int:
    """``db_pool_max`` of ``services/webservice.yaml``, or ``0`` when this install has no webservice.

    The pool the check counts is the one the service itself would build: the same file, the same key
    and the same default (``services/webservice/db_pool.py``). An installation that never installed
    the service runs no such pool and adds no connection.
    """
    path = Path(os.path.join(str(config_dir or ''), 'services', 'webservice.yaml'))
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return 0
    try:
        from ruamel.yaml import YAML

        data = YAML(typ='safe').load(text)
    except Exception:  # noqa: BLE001 - an unparsable file is the service's own problem
        return POOL_WEB_DEFAULT
    if not isinstance(data, Mapping):
        return 0
    block = data.get(DEFAULT_TAG) if isinstance(data.get(DEFAULT_TAG), Mapping) else data
    return _int_or(block.get('db_pool_max'), POOL_WEB_DEFAULT)


@dataclass
class Observation:
    """One short-lived connection's answers, and the three ways it can fail.

    ``unavailable`` is set when the node's database URL could not be read at all (nothing to
    connect TO); ``error`` when the connection was refused (the reachability verdict); a read that
    fails AFTER the connection answered sets ``read_error`` instead, so the report says PASS about
    the connection and UNKNOWN about the rows it could not read.
    """

    max_connections: int | None = None
    stats: dict[str, NodeStats] | None = None
    plugins: dict[str, str] | None = None
    unavailable: BaseException | None = None
    error: BaseException | None = None
    read_error: BaseException | None = None


async def gather(node: Any, node_name: str | None = None, *,
                 connect: Callable[..., Any] | None = None,
                 extra_pools: Sequence[str] = (),
                 suggested_executor_threads: int = 8) -> list[Finding]:
    """Every check for this node's installation, or for *node_name* alone.

    ONE connection carries ``max_connections``, the ``nodestats`` reads and the plugin versions, and
    it is closed before the checks run. A database that refuses turns into the reachability FAIL and
    the rest of the report still renders — the operator sees every other problem in the same pass.
    """
    blocks = read_node_blocks(getattr(node, 'config_dir', None))
    if node_name:
        blocks = {name: block for name, block in blocks.items() if name == node_name}
    if not blocks:
        return [Finding(STATUS_UNKNOWN, "nodes.yaml",
                        f"nodes.yaml of this installation could not be read (checked now), so no "
                        f"configuration check could run"
                        + (f" for node {node_name}" if node_name else "") + ".")]
    main_database = _main_database(node)
    cluster_url = main_database.get('url')
    web_pool_max = read_webservice_pool_max(getattr(node, 'config_dir', None))
    databases = [node_database(name, block, cluster_url, web_pool_max, main_database)
                 for name, block in blocks.items()]

    observation = await _observe(node, connect)

    reason = _reason(observation.read_error or observation.unavailable or observation.error)
    findings: list[Finding] = [connection_headroom(databases, observation.max_connections, reason),
                               reachability(observation.error, observation.unavailable)]
    for database in databases:
        stats = None if observation.stats is None else observation.stats.get(database.node, EMPTY_STATS)
        findings.append(pool_sanity(database))
        findings.extend(pool_coverage(database,
                                      expected_pools(database,
                                                     extra_pools if database.node == node.name else ()),
                                      stats, reason))
        findings.append(executor_state(database, stats, suggested_executor_threads, reason))
    findings.extend(migration_state(observation.plugins, declared_versions(),
                                    node_name or node.name, reason))
    findings.append(federation(databases))
    return findings


def _reason(exc: BaseException | None) -> str | None:
    """One line of an exception, for the UNKNOWN sentences that have to say why."""
    if exc is None:
        return None
    text = ' '.join(str(exc).split())
    return text[:160] or exc.__class__.__name__


async def _observe(node: Any, connect: Callable[..., Any] | None) -> Observation:
    """Read the four inputs over ONE short-lived connection; a refusal is the verdict."""
    observation = Observation(stats={}, plugins={})
    try:
        url = node.get_database_urls()[1]
    except Exception as ex:  # noqa: BLE001 - no readable URL means there is nothing to connect to
        observation.unavailable = ex
        observation.stats = None
        observation.plugins = None
        return observation
    connect = connect or _connect
    try:
        conn = await connect(url, connect_timeout=CONNECT_TIMEOUT)
    except Exception as ex:  # noqa: BLE001 - a connect error IS the reachability verdict
        observation.error = ex
        observation.stats = None
        observation.plugins = None
        return observation
    try:
        observation.max_connections = _first(await _fetch(conn, MAX_CONNECTIONS_SQL))
        for node_, pool, minutes in await _fetch(conn, COVERAGE_SQL):
            stats = observation.stats.get(str(node_), NodeStats())
            pools = dict(stats.pools)
            pools[str(pool)] = float(minutes or 0)
            observation.stats[str(node_)] = NodeStats(pools=pools, waits=stats.waits)
        for node_, wait_ms in await _fetch(conn, WAITS_SQL):
            stats = observation.stats.get(str(node_), EMPTY_STATS)
            observation.stats[str(node_)] = NodeStats(pools=stats.pools,
                                                      waits=stats.waits + (int(wait_ms or 0),))
        for plugin, version in await _fetch(conn, VERSIONS_SQL):
            observation.plugins[str(plugin)] = str(version)
    except Exception as ex:  # noqa: BLE001 - the reads failed after the connection answered
        observation.read_error = ex
        observation.max_connections = None
        observation.stats = None
        observation.plugins = None
    finally:
        try:
            await conn.close()
        except Exception:  # noqa: BLE001 - closing a dead connection must not raise
            pass
    return observation


async def _connect(url: str, connect_timeout: int = 5):
    import psycopg

    return await psycopg.AsyncConnection.connect(url, connect_timeout=connect_timeout)


async def _fetch(conn: Any, sql: str) -> list[tuple]:
    cursor = await conn.execute(sql)
    rows = await cursor.fetchall()
    return [tuple(row) for row in rows]


def _first(rows: list[tuple]) -> Any:
    """The first column of the first row, for a statement that answers one aggregate."""
    row = rows[0] if rows else None
    return row[0] if row else None


def declared_versions() -> dict[str, str | None]:
    """The version each checked plugin's code ships, read from its own module."""
    versions: dict[str, str | None] = {}
    for plugin in CHECKED_PLUGINS:
        try:
            module = __import__(f'plugins.{plugin}.version', fromlist=['__version__'])
            versions[plugin] = str(module.__version__)
        except Exception:  # noqa: BLE001 - an unreadable version is an UNKNOWN, not a crash
            versions[plugin] = None
    return versions


def _main_database(node: Any) -> Mapping[str, Any]:
    """main.yaml's ``database`` block: where the cluster database url and its pool size live."""
    config = getattr(node, 'config', None)
    if not isinstance(config, Mapping):
        return {}
    database = config.get('database')
    return database if isinstance(database, Mapping) else {}


def _dbname(url: Any) -> str | None:
    if not isinstance(url, str) or not url:
        return None
    try:
        return urlparse(url).path or None
    except ValueError:
        return None


def _as_int(value: Any, default: int | None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _int_or(value: Any, default: int) -> int:
    """*value* as an int, or *default* — for a field that always carries a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _version_key(text: Any) -> tuple[int, ...]:
    """A version string as comparable integers (``3.10`` sorts above ``3.9``)."""
    parts = []
    for chunk in str(text).replace('v', '').split('.'):
        digits = ''.join(x for x in chunk if x.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


# --------------------------------------------------------------------------- the check census

CHECKS: tuple[CheckSpec, ...] = (
    CheckSpec("connection headroom",
              lambda: [connection_headroom([NodeDatabase(node=f"n{i}", pool_max=40)
                                           for i in range(5)], 100)]),
    CheckSpec("pool sanity",
              lambda: [pool_sanity(NodeDatabase(node="Legion", pool_min=40, pool_max=10)),
                       pool_sanity(NodeDatabase(node="Legion", pool_timeout=90.0))]),
    CheckSpec("database reachable",
              lambda: [reachability(psycopg_operational_error())],
              window="checked now"),
    CheckSpec("pool writer",
              lambda: pool_coverage(NodeDatabase(node="Legion"),
                                    ("SyncPool", "AsyncPool"),
                                    NodeStats(pools={"SyncPool": 0.2})),
              window="last 10 minutes"),
    CheckSpec("schema",
              lambda: migration_state({"admin": "3.2", "monitoring": "1.0"},
                                      {"admin": "3.4", "monitoring": "3.5"}, "Legion")),
    CheckSpec("executor threads",
              lambda: [executor_state(NodeDatabase(node="Legion"),
                                      NodeStats(waits=(1200, 3000, 5000, 4000)))],
              window="last hour"),
    CheckSpec("federation",
              lambda: [federation([NodeDatabase(node="Legion"), NodeDatabase(node="Arena",
                                                                           federated=True)])]),
)


def psycopg_operational_error() -> BaseException:
    """A refused connection, built without a database: the reachability check's own error."""
    import psycopg

    return psycopg.OperationalError("connection failed: Connection refused")
