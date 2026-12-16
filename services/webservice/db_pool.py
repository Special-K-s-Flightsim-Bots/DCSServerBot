"""The webservice's OWN database pool.

The public site and the admin console read through this pool and nothing else, so a page — however
slow, however many visitors — can never take a connection the bot's own work needs. The pool is
built from the conninfo the node already resolved (never rebuilt here) and lives exactly as long as
the service does.

:func:`pool` NEVER falls back to the node's pool: a page that runs before :func:`start` — or after
:func:`close` — answers ``None`` and renders its own empty state, which is what every site read
already handles.
"""
from __future__ import annotations

import asyncio
import logging

from contextlib import suppress
from psycopg_pool import AsyncConnectionPool
from typing import Any

log = logging.getLogger(__name__)

#: The pool's own name, in psycopg_pool's logs and in ``get_stats()``.
POOL_NAME = "WebServicePool"

#: The resolved defaults. A config that states none of them gets exactly these.
DEFAULT_MIN = 2
DEFAULT_MAX = 8
DEFAULT_TIMEOUT = 10.0
DEFAULT_STATEMENT_TIMEOUT = 15000
DEFAULT_MAX_IDLE = 600.0

#: How often the stats watcher reads the pool's counters.
STATS_SECONDS = 60.0

#: The connection arguments the node's own pools use, plus the statement timeout this module adds.
CONNECT_KWARGS: dict[str, Any] = {
    'connect_timeout': 10,
    'keepalives': 1,
    'keepalives_idle': 30,
    'keepalives_interval': 10,
    'keepalives_count': 3,
}

_pool: Any = None
_stats_task: Any = None
#: set once the watcher has reported a request that gave up waiting for a connection
_warned_timeout = False


def _int(value: Any, default: int) -> int:
    """*value* as an int, or *default* for anything that is not a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float) -> float:
    """*value* as a float, or *default* for anything that is not a number."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _max_idle(node: Any) -> float:
    """The node's own ``database.max_idle`` when it is reachable, else :data:`DEFAULT_MAX_IDLE`."""
    try:
        database = node.locals.get("database", node.config.get("database")) or {}
        return _float(database.get("max_idle"), DEFAULT_MAX_IDLE)
    except Exception:  # noqa: BLE001 - an unreadable node config is the default, never an error
        return DEFAULT_MAX_IDLE


def resolved(config: dict | None = None) -> dict[str, Any]:
    """The pool settings *config* resolves to, every default filled in.

    The one place the four keys are read, so the log line, the pool and a caller that asks all
    answer the same numbers.
    """
    cfg = config or {}
    min_size = _int(cfg.get("db_pool_min"), DEFAULT_MIN)
    max_size = _int(cfg.get("db_pool_max"), DEFAULT_MAX)
    return {
        "min_size": max(min_size, 0),
        "max_size": max(max_size, min_size, 1),
        "timeout": _float(cfg.get("db_pool_timeout"), DEFAULT_TIMEOUT),
        "statement_timeout": _int(cfg.get("db_statement_timeout"), DEFAULT_STATEMENT_TIMEOUT),
    }


async def start(node: Any, config: dict | None = None) -> None:
    """Create the webservice's pool from the conninfo *node* already holds.

    Idempotent: a second call on a live pool does nothing, so a service that starts twice (a
    master/agent switch) keeps the ONE pool. A node with no pool yet (an early boot, a test double)
    creates nothing — :func:`pool` then answers ``None``.
    """
    global _pool, _stats_task, _warned_timeout
    if _pool is not None:
        return
    conninfo = getattr(getattr(node, "apool", None), "conninfo", None)
    if not conninfo:
        log.warning("WebService: no database conninfo to build the web pool from; pages will "
                    "render their empty state.")
        return
    settings = resolved(config)
    kwargs = dict(CONNECT_KWARGS)
    kwargs["application_name"] = f"DCSSB:{getattr(node, 'name', 'node')}/{POOL_NAME}"
    kwargs["options"] = f"-c statement_timeout={settings['statement_timeout']}"
    pool = AsyncConnectionPool(
        conninfo=conninfo, name=POOL_NAME,
        min_size=settings["min_size"], max_size=settings["max_size"],
        timeout=settings["timeout"], max_idle=_max_idle(node), num_workers=2,
        open=False, kwargs=kwargs, check=AsyncConnectionPool.check_connection,
    )
    try:
        await pool.open()
    except Exception:  # noqa: BLE001 - a pool that cannot open is a pool the pages do without
        log.exception("WebService: the database pool could not be opened; pages will render their "
                      "empty state.")
        with suppress(Exception):
            await pool.close()
        return
    _pool = pool
    _warned_timeout = False
    log.debug("WebService: database pool '%s' started (min=%d, max=%d, timeout=%.1fs, "
              "statement_timeout=%dms).", POOL_NAME, settings["min_size"], settings["max_size"],
              settings["timeout"], settings["statement_timeout"])
    if settings != resolved(None):
        log.info("WebService: database pool '%s' uses a non-default configuration (min=%d, max=%d, "
                 "timeout=%.1fs, statement_timeout=%dms); it costs at most %d connections on top of "
                 "the node's own pools.", POOL_NAME, settings["min_size"], settings["max_size"],
                 settings["timeout"], settings["statement_timeout"], settings["max_size"])
    _stats_task = asyncio.create_task(_watch_stats(pool))


async def _watch_stats(pool: Any) -> None:
    """Report the pool's counters: DEBUG detail every tick, one WARNING for a timed-out request."""
    global _warned_timeout
    while True:
        await asyncio.sleep(STATS_SECONDS)
        try:
            stats = pool.get_stats()
        except Exception:  # noqa: BLE001 - a closed pool ends the watch, it is not an error
            return
        log.debug("WebService: pool '%s' stats %s", POOL_NAME, stats)
        if not _warned_timeout and stats.get("requests_errors"):
            _warned_timeout = True
            log.warning("WebService: %d request(s) gave up waiting for a connection of pool '%s' "
                        "(timeout %.1fs, max %d connections).", stats["requests_errors"], POOL_NAME,
                        pool.timeout, pool.max_size)


async def close() -> None:
    """Close the pool, if one is open. Idempotent, and safe before :func:`start`."""
    global _pool, _stats_task
    task, _stats_task = _stats_task, None
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    pool, _pool = _pool, None
    if pool is not None:
        with suppress(Exception):
            await pool.close()


def pool() -> Any:
    """The webservice's live pool, or ``None`` before :func:`start` and after :func:`close`.

    Never the node's pool: a page with no webservice pool renders its empty state rather than
    drawing a connection the bot needs.
    """
    live = _pool
    if live is None or getattr(live, "closed", False):
        return None
    return live
