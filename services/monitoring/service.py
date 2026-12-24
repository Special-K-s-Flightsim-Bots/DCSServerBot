from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import psutil
import psycopg
import psycopg_pool
import shutil
import sys
import time

if sys.platform == 'win32':
    import win32api
    import win32con
    import win32gui
    import win32process
    from minidump.utils.createminidump import create_dump, MINIDUMP_TYPE

from core import Status, Server, ServerImpl, Autoexec, utils, InstanceImpl, ServerMaintenanceManager
from core.services.base import Service
from core.services.registry import ServiceRegistry
from core.utils.validators import get_node_data
from collections import Counter
from datetime import datetime, timezone
from discord.ext import tasks
from psycopg.rows import dict_row
from typing import Any, cast
from urllib.parse import urlparse

from ..servicebus import ServiceBus
from ..bot import BotService
from . import poolhealth

__all__ = [
    "MonitoringService"
]

#: Live task count at or above which the census names the coroutines behind it.
#: A healthy bot runs tens to a few hundred tasks.
TASK_CENSUS_FLOOR = 500
#: Minimum seconds between two census lines while the count stays above the floor.
TASK_CENSUS_EVERY = 60.0
#: Coroutine groups named in one census line.
TASK_CENSUS_TOP = 10
#: Name used for a task whose coroutine exposes no ``__qualname__``.
TASK_CENSUS_UNKNOWN = '<unknown>'

#: Hard ceiling on the pool diagnosis, independent of ``connect_timeout``.
DIAGNOSIS_TIMEOUT = 5.0


def _as_int(value: Any, default: int) -> int:
    """*value* as an int, or *default* for anything that is not a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

#: One ``pg_stat_activity`` snapshot of this database, with the blockers of every session.
#: ``blocking_pids`` is filled by the query so the pure interpreter never opens a connection.
ACTIVITY_SQL = """
    SELECT pid,
           application_name,
           state,
           query_start,
           xact_start,
           state_change,
           wait_event_type,
           wait_event,
           query,
           pg_blocking_pids(pid) AS blocking_pids
      FROM pg_stat_activity
     WHERE datname = current_database()
       AND pid <> pg_backend_pid()
"""

#: The ceiling in force, read in the same pass as the activity: the server's ``max_connections``
#: and the role's own ``rolconnlimit``. A managed server hands out the role's limit, which can be
#: orders of magnitude below ``max_connections`` — that is the number the owner actually hits.
CEILING_SQL = """
    SELECT current_setting('max_connections')::int AS max_connections,
           (SELECT rolconnlimit
              FROM pg_roles
             WHERE rolname = current_user) AS role_connection_limit
"""

#: The ceiling when the role's own limit cannot be read: ``max_connections`` alone.
MAX_CONNECTIONS_SQL = "SELECT current_setting('max_connections')::int AS max_connections"


def optional_int(value: Any) -> int | None:
    """*value* as a positive integer, or ``None``: an unusable override is ignored, never guessed."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def coroutine_counts(tasks) -> Counter:
    """Count the tasks per coroutine ``__qualname__``.

    A coroutine without ``__qualname__`` counts as ``TASK_CENSUS_UNKNOWN`` instead of raising.
    """
    counts = Counter()
    for task in tasks:
        name = getattr(task.get_coro(), '__qualname__', None) or TASK_CENSUS_UNKNOWN
        counts[name] += 1
    return counts


@ServiceRegistry.register(depends_on=[ServiceBus])
class MonitoringService(Service):

    #: Census state. Declared on the class so a service built without __init__ (tests) starts clean.
    _census_last_logged: float | None = None
    _census_last_count: int = 0
    _census_high: int = 0
    _census_above: bool = False

    def __init__(self, node):
        super().__init__(node, name="Monitoring")
        self.bus = None
        self.io_counters = {}
        self.net_io_counters = None
        self.space_warning_sent: dict[str, bool] = {}
        self.space_alert_sent: dict[str, bool] = {}
        self._bot = None
        self._census_last_logged = None
        self._census_last_count = 0
        self._census_high = 0
        self._census_above = False
        self._pool_states: dict[str, poolhealth.PoolState] = {}

    @property
    def bot(self) -> BotService:
        if not self._bot:
            self._bot = ServiceRegistry.get(BotService)
        return self._bot

    async def start(self):
        await super().start()
        self.bus = cast(ServiceBus, ServiceRegistry.get(ServiceBus))
        if sys.platform == 'win32' and 'DCS' in self.node.locals:
            install_drive = os.path.splitdrive(os.path.expandvars(self.node.locals['DCS']['installation']))[0]
            self.space_warning_sent[install_drive] = False
            self.space_alert_sent[install_drive] = False
            if install_drive != 'C:':
                self.space_warning_sent['C:'] = False
                self.space_alert_sent['C:'] = False
        self.check_autoexec()
        self.monitoring.add_exception_type(psycopg.DatabaseError)
        utils.safe_start(self.monitoring)
        if self.get_config().get('time_sync', False):
            time_server = self.get_config().get('time_server', None)
            if time_server:
                if sys.platform == 'win32':
                    try:
                        # noinspection PyUnresolvedReferences
                        retval = ctypes.windll.shell32.ShellExecuteW(
                            None,
                            "runas", 'w32tm', f'/config /manualpeerlist:{time_server} /syncfromflags:MANUAL',
                            None, 1
                        )
                        if retval > 31:
                            self.log.info(f"- Time server configured as {time_server}.")
                        else:
                            self.log.info(f"- Could not configure time server, errorcode: {retval}")
                    except OSError as ex:
                        if ex.winerror == 740:
                            self.log.error("You need to disable User Access Control (UAC), "
                                           "to use the automated time sync.")
                        raise
                else:
                    # not implemented for UNIX
                    pass

            utils.safe_start(self.time_sync)

    async def stop(self):
        if self.get_config().get('time_sync', False):
            await utils.safe_cancel(self.time_sync)
        await utils.safe_cancel(self.monitoring)
        await super().stop()

    async def switch(self, master: bool):
        await super().switch(master)
        self._bot = None

    def check_autoexec(self):
        for instance in self.node.instances.values():
            try:
                cfg = Autoexec(cast(InstanceImpl, instance))
                if cfg.crash_report_mode is None:
                    self.log.info('  => Adding crash_report_mode = "silent" to autoexec.cfg')
                    cfg.crash_report_mode = 'silent'
                elif cfg.crash_report_mode != 'silent':
                    self.log.warning('=> crash_report_mode is NOT "silent" in your autoexec.cfg! DCSServerBot '
                                     'will not work properly on DCS crashes, please change it manually to "silent" '
                                     'to avoid that.')
            except Exception as ex:
                self.log.error(f"  => Error while parsing autoexec.cfg: {ex.__repr__()}")

    async def warn_admins(self, server: Server, title: str, message: str, logfile: str | None = None) -> None:
        message += f"\nThe {logfile or 'dcs-<timestamp>.log'} can be pulled with /download\n" \
                   f"If the scheduler is configured for this server, it will relaunch it automatically."
        await self.bot.alert(title, message, server=server, filename=logfile)

    def snapshot_log(self, server: Server, now: datetime) -> str | None:
        """Copy the server's DCS log aside and return the copy's path, or ``None`` for no copy.

        Candidates are tried in order and the FIRST non-empty one is copied: ``dcs.log``, then
        ``dcs.log.old`` — DCS's own rotation name for the previous run. A crash inside the first
        seconds after a (re)start leaves ``dcs.log`` existing but empty, because DCS re-creates it
        at every start; what the operator wants is then still in ``dcs.log.old``.

        No copy is written when every candidate is missing or empty: a zero-byte ``dcs-<ts>.log``
        in the log directory would be offered by /download as if it were the crash log.

        A copy that cannot be written (a file another process holds exclusively) is logged and
        reported as no copy, so the crash warning itself is still delivered.
        """
        log_dir = os.path.join(server.instance.home, 'Logs')
        for name in ('dcs.log', 'dcs.log.old'):
            source = os.path.join(log_dir, name)
            try:
                if os.path.isfile(source) and os.path.getsize(source) > 0:
                    break
            except OSError:
                continue
        else:
            return None
        target = os.path.join(log_dir, f"dcs-{now.strftime('%Y%m%d-%H%M%S')}.log")
        try:
            shutil.copy2(source, target)
        except OSError as ex:
            self.log.warning(f"Could not copy {source} for the crash report: {ex}")
            return None
        return target

    async def check_popups(self):
        # check for blocked processes due to window popups
        for title in [
            "Can't run",
            "Login Failed",
            "DCS Login",
            "Authorization failed",
            "Login session has expired",
            "Mission script error"
        ]:
            handle = win32gui.FindWindowEx(None, None, None, title)
            if handle:
                if title == "Mission script error":
                    def callback(hwnd, extra):
                        if win32gui.GetWindowText(hwnd) == "OK":  # Find the child with "OK" text
                            extra.append(hwnd)

                    child_windows = []
                    win32gui.EnumChildWindows(handle, callback, child_windows)

                    if child_windows:
                        # Press the OK button
                        ok_button_handle = child_windows[0]
                        # noinspection PyUnresolvedReferences
                        win32api.SendMessage(ok_button_handle, win32con.BM_CLICK, 0, 0)
                        return

                _, pid = win32process.GetWindowThreadProcessId(handle)
                for server in [x for x in self.bus.servers.values() if not x.is_remote]:
                    if server.process and server.process.pid == pid:
                        if server.maintenance:
                            self.log.warning(f"Popup with title \"{title}\" ignored on server {server.name} due to "
                                             f"maintenance mode.")
                            return
                        await server.shutdown(force=True)
                        await self.bot.audit(f'Server killed due to a popup with title "{title}".',
                                              server=server)

    async def kill_hung_server(self, server: Server):
        message = (f"Can't reach server \"{server.name}\" for more than "
                   f"{int(server.instance.locals.get('max_hung_minutes', 3))} minutes. Killing ...")
        self.log.warning(message)
        now = datetime.now(timezone.utc)
        if server.process and server.process.is_running():
            if sys.platform == 'win32':
                try:
                    filename = os.path.join(server.instance.home, 'Logs',
                                            f"{now.strftime('dcs-%Y%m%d-%H%M%S')}.dmp")

                    # Save all handlers before create_dump
                    root = logging.getLogger()
                    saved_handlers = root.handlers[:]

                    await asyncio.to_thread(create_dump, server.process.pid, filename,
                                            MINIDUMP_TYPE.MiniDumpNormal, True)

                    # Restore the original loggers
                    root.handlers = saved_handlers
                except OSError:
                    self.log.debug("No minidump created due to an error (Linux?).")
            server.process.kill()
        else:
            await server.shutdown(True)
        server.process = None
        log_copy = self.snapshot_log(server, now)

        await self.bot.audit("Server killed due to a hung state.", server=server)
        server.status = Status.SHUTDOWN
        if server.locals.get('ping_admin_on_crash', True):
            await self.warn_admins(
                server, title=f'Server \"{server.name}\" killed due to a hung state', message=message, logfile=log_copy
            )

    async def heartbeat(self):
        for server in self.bus.servers.values():  # type: ServerImpl
            # don't test remote servers or servers that are not initialized or shutdown
            if server.is_remote or server.status in [Status.UNREGISTERED, Status.SHUTTING_DOWN, Status.SHUTDOWN]:
                continue
            # check if the process is dead (on loading it might take some seconds for the process to appear)
            if server.process and not await server.is_running():
                # if we are shutting down already, continue
                if server.status in [Status.UNREGISTERED, Status.SHUTTING_DOWN, Status.SHUTDOWN]:
                    server.status = Status.SHUTDOWN
                    continue
                # we do not need to warn if the server was just launched manually
                if server.maintenance and server.status == Status.LOADING:
                    continue
                # only escalate if the server was not stopped (maybe the process was manually shut down)
                if server.status != Status.STOPPED:
                    log_copy = self.snapshot_log(server, datetime.now(timezone.utc))
                    title = f'Server "{server.name}" died!'
                    message = 'Setting state to SHUTDOWN.'
                    self.log.warning(title + ' ' + message)
                    if server.locals.get('ping_admin_on_crash', True):
                        await self.warn_admins(server, title=title, message=message, logfile=log_copy)
                    await self.bot.audit(f'Server died.', server=server)
                server.status = Status.SHUTDOWN
                continue
            # No, check if the process is still doing something
            try:
                await server.keep_alive()
                # check if the server is alive
                if server.status == Status.LOADING:
                    max_hung = int(server.instance.locals.get('max_hung_minutes', 3)) * 2
                else:
                    max_hung = int(server.instance.locals.get('max_hung_minutes', 3))
                if (datetime.now(timezone.utc) - server.last_seen).total_seconds() / 60 > max_hung:
                    await self.kill_hung_server(server)
                    continue
                if server.status in [Status.RUNNING, Status.PAUSED]:
                    # check extension states
                    for ext in [
                        x for x in server.extensions.values()
                        if x.enabled and not await asyncio.to_thread(x.is_running)
                    ]:
                        try:
                            # double-check as we might have been in the restart phase
                            if server.status not in [Status.RUNNING, Status.PAUSED]:
                                break
                            self.log.warning(f"{ext.name} died - restarting ...")
                            await ext.startup()
                        except Exception as ex:
                            self.log.exception(ex)
            except Exception as ex:
                self.log.exception(ex)

    async def nodestats(self):
        bus = ServiceRegistry.get(ServiceBus)
        dcs_queue = sum(x.qsize() for x in bus.udp_server.message_queue.values())
        asyncio_queue = len(asyncio.all_tasks(self.bus.loop))
        # the rows to evaluate, collected while the write connection is held and evaluated after
        # it is given back: the diagnosis opens its own connection and may take a few seconds
        written: list[tuple[str, Any, dict]] = []
        try:
            async with self.apool.connection() as conn:
                for name, pool in self.stat_pools():
                    try:
                        pstats: dict = pool.get_stats()
                        await conn.execute("""
                            INSERT INTO nodestats (
                                node, pool, pool_available, requests_queued, requests_wait_ms,
                                dcs_queue, asyncio_queue
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """, (self.node.name,
                              name,
                              pstats.get('pool_available', 0),
                              pstats.get('requests_queued', 0),
                              pstats.get('requests_wait_ms', 0),
                              dcs_queue,
                              asyncio_queue
                        ))
                        pool.pop_stats()
                        written.append((name, pool, pstats))
                    except psycopg.Error:
                        # a database fault is not one pool's own: it costs the minute, as before
                        raise
                    except Exception as ex:
                        self.log.warning(f"Could not write the nodestats row of pool {name}: {ex}")
        except psycopg_pool.PoolClosed:
            pass
        for name, pool, pstats in written:
            # the row is written; a pool that has been critical long enough earns a message
            try:
                await self.pool_health(name, pool, pstats)
            except Exception as ex:  # noqa: BLE001 - one pool must not cost the others
                self.log.warning(f"Could not assess pool {name}: {ex}")

    def pool_thresholds(self) -> dict[str, Any]:
        """The ``thresholds.Pool`` block with the code defaults filled in, exactly like ``Drive``.

        ``connection_ceiling`` stays ``None`` when the operator sets none: the diagnosis then reads
        the ceiling from the database itself.
        """
        block = self.get_config().get('thresholds', {}).get('Pool', {}) or {}
        return {
            'warn_minutes': int(block.get('warn_minutes', poolhealth.DEFAULT_WARN_MINUTES)),
            'alert_wait_ms': int(block.get('alert_wait_ms', poolhealth.DEFAULT_ALERT_WAIT_MS)),
            'connection_ceiling': optional_int(block.get('connection_ceiling')),
            'message': block.get('message'),
        }

    def node_count(self) -> int:
        """How many nodes share the database's connections: the ``nodes.yaml`` list, else just one.

        A pool's advice is a share of one ceiling, so the split needs the number of nodes drawing
        from it. An unreadable configuration counts this node alone: a budget of one node's pool is
        still honest, a budget that pretends no other node exists would not be.
        """
        try:
            return max(1, len(get_node_data().nodes))
        except Exception:  # noqa: BLE001 - a config oddity must not cost the diagnosis
            return 1

    def node_pools(self) -> poolhealth.NodePools:
        """The pools this node runs beside its async pool, at the sizes it is configured with.

        ``SyncPool`` is read from the node's own ``database`` block; ``ClusterPool`` is read from
        ``main.yaml``'s block, because that block names the cluster database it connects to — its
        ``pool_max`` IS the cluster pool's size — and it is counted only when this node has its own
        cluster database. The webservice's pool is read from the pool that is actually running in
        this process, because a service that is not started holds no connections.
        """
        node_database = {}
        main_database = {}
        try:
            config = self.node.config or {}
            if not isinstance(config, dict):
                config = {}
            node_database = self.node.locals.get("database", config.get("database")) or {}
        except Exception:  # noqa: BLE001 - an unreadable config falls back to the code's sizes
            node_database = {}
        try:
            config = self.node.config or {}
            if not isinstance(config, dict):
                config = {}
            main_database = config.get("database") or {}
        except Exception:  # noqa: BLE001 - an unreadable config falls back to the code's sizes
            main_database = {}
        cluster = 0
        if self._federated():
            # main.yaml's database block IS the cluster database's configuration: its pool_max is
            # the cluster pool's max, exactly as the node's block sizes the async pool.
            cluster = _as_int(main_database.get('pool_max'), poolhealth.DEFAULT_POOL_MAX)
        return poolhealth.NodePools.for_pool_max(
            _as_int(node_database.get('pool_max'), poolhealth.DEFAULT_POOL_MAX),
            sync=node_database.get('pool_max_sync'),
            cluster=cluster,
            web=self._webservice_pool_max())

    def _federated(self) -> bool:
        """Whether this node's local and cluster databases are two different databases."""
        try:
            local_url, cluster_url = self.node.get_database_urls()
        except Exception:  # noqa: BLE001 - the cluster pool is only known from the node
            return False
        return urlparse(local_url).path != urlparse(cluster_url).path

    def _webservice_pool_max(self) -> int:
        """The webservice pool's size when it runs in this process, else ``0``."""
        try:
            from services.webservice import db_pool
        except Exception:  # noqa: BLE001 - an installation without the webservice counts no pool
            return 0
        live = db_pool.pool()
        if live is None:
            return 0
        return _as_int(getattr(live, 'max_size', None), poolhealth.DEFAULT_POOL_MAX_WEB)


    def _pool_state(self, name: str) -> poolhealth.PoolState:
        """The per ``(node, pool)`` debounce state, created on first sight and re-read from config."""
        states = self.__dict__.setdefault('_pool_states', {})
        state = states.setdefault(name, poolhealth.PoolState())
        thresholds = self.pool_thresholds()
        state.warn_minutes = thresholds['warn_minutes']
        state.alert_wait_ms = thresholds['alert_wait_ms']
        return state

    async def pool_health(self, name: str, pool: Any, pstats: dict) -> str | None:
        """Evaluate one pool's freshly written minute: warn, alert, note recovery, or stay silent.

        The diagnosis runs only for a minute that earns a message, on its own connection, and can
        never hold the message back: a failed or timed-out diagnosis leaves the measured line in
        place and appends nothing. A minute that is full but delayed nobody, or a queued burst whose
        mean wait stays below the alert threshold, is logged at DEBUG once per episode and never
        pushed.
        """
        available = int(pstats.get('pool_available', 0) or 0)
        queued = int(pstats.get('requests_queued', 0) or 0)
        wait_total_ms = int(pstats.get('requests_wait_ms', 0) or 0)
        pool_timeout = bool(pstats.get('requests_errors'))
        state = self._pool_state(name)
        state.zeroed = state.zeroed + 1 if available == 0 else 0
        level, _ = poolhealth.should_warn(state, available=available, wait_ms=wait_total_ms,
                                          queued=queued, minutes_zeroed=state.zeroed,
                                          pool_timeout=pool_timeout)
        if level is None:
            return None
        if level == poolhealth.LEVEL_NOTE:
            await self._emit_pool_note(name, pool, pstats, state)
            return None
        verdict = None
        if level in (poolhealth.LEVEL_WARN, poolhealth.LEVEL_ALERT):
            try:
                verdict = await self.assess_pool(name, pool)
            except Exception as ex:  # noqa: BLE001 - a failed diagnosis must not mute the warning
                self.log.debug(f"The diagnosis of pool {name} raised: {ex}")
                verdict = None
        message = self.render_pool_message(name, pstats, level, state, verdict,
                                           self.pool_thresholds()['message'],
                                           pool_max=getattr(pool, 'max_size', None))
        await self._emit_pool_message(level, name, message)
        return message

    async def assess_pool(self, name: str, pool: Any) -> poolhealth.Verdict | None:
        """Diagnose a critical pool on an INDEPENDENT connection, never borrowing from it.

        The federation pool is not assessed: its database can be a different DBMS on a different
        server. A pool with no conninfo, or a diagnosis that raises or times out, answers ``None``.
        """
        if name == 'ClusterPool' or getattr(pool, 'name', None) == 'ClusterPool':
            return poolhealth.not_assessed()
        conninfo = getattr(pool, 'conninfo', None)
        if not conninfo:
            return None
        pool_max = getattr(pool, 'max_size', None)
        thresholds = self.pool_thresholds()
        # read on the loop: the sizes come from this node's config and the running webservice pool
        other_pools = self.node_pools()
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._diagnose_sync, conninfo, name, pool_max,
                                  thresholds['connection_ceiling'], self.node_count(),
                                  other_pools),
                timeout=DIAGNOSIS_TIMEOUT)
        except Exception as ex:  # noqa: BLE001 - the diagnosis is best effort, always
            self.log.debug(f"The diagnosis of pool {name} did not finish: {ex}")
            return None

    def _diagnose_sync(self, conninfo: str, name: str, pool_max: int | None,
                       connection_ceiling: int | None = None,
                       node_count: int = 1,
                       other_pools: poolhealth.NodePools | None = None) -> poolhealth.Verdict:
        """Open one connection from *conninfo*, read the ceiling and ``pg_stat_activity``, interpret.

        A refused connection is a verdict of its own: the server that cannot hand out a slot is
        already the answer, and no query can run. The ceiling and the activity are read on the one
        connection this method opens — the role's limit falling back to ``max_connections`` — so a
        diagnosis never costs a second slot of the ceiling it is judging.
        """
        try:
            conn = psycopg.connect(conninfo, connect_timeout=5)
        except Exception as exc:  # noqa: BLE001 - a connect error IS the verdict
            return poolhealth.classify_connect_error(exc)
        try:
            conn.autocommit = True
            with conn.cursor(row_factory=dict_row) as cur:
                try:
                    cur.execute(CEILING_SQL)
                    row = cur.fetchone()
                except psycopg.Error:
                    # a role limit that cannot be read leaves max_connections in charge
                    cur.execute(MAX_CONNECTIONS_SQL)
                    row = cur.fetchone()
                row = row or {}
                max_connections = row.get('max_connections')
                role_limit = row.get('role_connection_limit')
                cur.execute(ACTIVITY_SQL)
                rows = [dict(session) for session in cur.fetchall()]
        finally:
            conn.close()
        return poolhealth.interpret_activity(
            rows, now=datetime.now(timezone.utc), max_connections=max_connections,
            role_limit=role_limit, connection_ceiling=connection_ceiling,
            node_count=node_count, pool_name=name, pool_max=pool_max,
            other_pools=other_pools)

    def pool_observed(self, available: int, queued: int, wait_total_ms: int, reason: str,
                      pool_max: int | None = None) -> str:
        """This pool's own measurement, as the subject of the message: held, queued, then *reason*.

        *queued* counts the requests that had to wait during the minute; *wait_total_ms* is their
        combined wait. With queued requests the line carries both numbers and the mean per request,
        and never reports the idle connections at the sampling instant as evidence about the burst.
        A minute with no queued request keeps the free-connection sentence. *reason* is the clause
        naming the rule that fired and its threshold, built by :func:`poolhealth.level_reason`;
        empty when no rule fired for this minute, and then the message claims no threshold at all.
        """
        if queued > 0:
            total_s = wait_total_ms / 1000.0
            mean_s = poolhealth.mean_wait_ms(wait_total_ms, queued) / 1000.0
            hosts = f"The pool has {pool_max} connections" if pool_max else "The pool"
            requests = 'request had' if queued == 1 else 'requests had'
            measured = (f"{hosts} and {queued} {requests} to wait for a connection in the last "
                        f"minute ({total_s:.1f} s in total, {mean_s:.2f} s each on average)")
        else:
            if available == 0:
                if pool_max:
                    head = f"The pool was full ({pool_max} of {pool_max} connections in use)"
                else:
                    head = "The pool was full (no connection was free)"
            elif pool_max:
                head = f"The pool had {available} of {pool_max} connections free"
            else:
                head = f"The pool had {available} connections free"
            measured = f"{head}, no requests had to wait"
        return f"{measured}, {reason}" if reason else measured

    async def _emit_pool_note(self, name: str, pool: Any, pstats: dict,
                              state: poolhealth.PoolState) -> None:
        """Log at DEBUG a minute that earns no pushed message: a queued burst or a full pool
        nobody waited on."""
        available = int(pstats.get('pool_available', 0) or 0)
        queued = int(pstats.get('requests_queued', 0) or 0)
        wait_total_ms = int(pstats.get('requests_wait_ms', 0) or 0)
        pool_max = getattr(pool, 'max_size', None)
        if queued > 0 and wait_total_ms > 0:
            observed = self.pool_observed(available, queued, wait_total_ms, "", pool_max)
            self.log.debug(f"{observed} \u2014 {name} on {self.node.name}: no action needed")
            return
        self.log.debug(
            f"The pool {name} on node {self.node.name} had no free connection for "
            f"{state.warn_minutes} consecutive minutes ({poolhealth.WARN_THRESHOLD_KEY}), "
            f"but no request waited for one "
            f"({queued} requests waiting, 0 s in total): no action needed")

    def render_pool_message(self, name: str, pstats: dict, level: str,
                            state: poolhealth.PoolState,
                            verdict: poolhealth.Verdict | None,
                            template: str | None = None,
                            pool_max: int | None = None) -> str:
        """Two lines: what happened, with the measured numbers, then the second line.

        The pool's own numbers lead and the rule that fired follows them, named with the threshold
        the operator set — an alert from one sample, a warning from a dwell — so a message that
        arrives after one minute is not a puzzle next to a configured three. The wait is carried as
        the minute's total and the mean per queued request, never as a longest wait. The server-wide
        figure in the verdict's facts follows as context. A minute in which no request waited is
        never told to grow the pool: the size is offered for a growing load, not demanded as a
        repair. Every path — warn, alert and a diagnosis that did not finish — ends with
        ``Do this: <edit>``; a recovery ends with the sentence that closes the incident, never an
        edit, never a ``Do this:``, and never the configured template's alert wording.
        """
        available = int(pstats.get('pool_available', 0) or 0)
        queued = int(pstats.get('requests_queued', 0) or 0)
        wait_total_ms = int(pstats.get('requests_wait_ms', 0) or 0)
        mean_wait = poolhealth.mean_wait_ms(wait_total_ms, queued)
        pool_timeout = bool(pstats.get('requests_errors'))
        thresholds = {'warn_minutes': state.warn_minutes, 'alert_wait_ms': state.alert_wait_ms}
        reason = poolhealth.level_reason(level, wait_ms=wait_total_ms, queued=queued,
                                         pool_timeout=pool_timeout, **thresholds)
        duration = poolhealth.level_duration(level, state.warn_minutes)
        trigger = poolhealth.level_trigger(level, **thresholds)
        observed = self.pool_observed(available, queued, wait_total_ms, reason, pool_max)
        delayed = wait_total_ms > 0 or pool_timeout
        if level == poolhealth.LEVEL_RECOVERY:
            if queued > 0:
                happened = "The pool has connections again"
            else:
                happened = f"The pool has connections again: {available} free"
            facts: tuple[str, ...] = ()
            action = 'This message closes the incident.'
            observed = None
        elif not delayed:
            if queued > 0:
                happened = ("The pool ran at its maximum and no request was held up for a "
                            "measurable time")
            else:
                happened = "The pool ran at its maximum and no request had to wait for a connection"
            facts = ()
            action = poolhealth.no_wait_action(pool_max, name)
        elif verdict is not None:
            happened, facts, action = verdict.happened, verdict.facts, verdict.action
        else:
            happened = 'The pool ran out of connections and the diagnosis did not finish'
            facts = ()
            action = ('check that the Postgres service answers on this machine; the pool\'s own '
                      'configuration is fine if it does.')
        body = poolhealth.Verdict(verdict.cause if verdict else level, happened, action, facts,
                                  instruction=level != poolhealth.LEVEL_RECOVERY)
        message = body.render(pool=name, node=self.node.name, observed=observed)
        if template and level != poolhealth.LEVEL_RECOVERY:
            return template.format(
                node=self.node.name, pool=name, available=available, queued=queued,
                wait_ms=wait_total_ms, wait_total_ms=wait_total_ms,
                mean_wait_ms=int(round(mean_wait)),
                duration=duration, trigger=trigger, reason=reason,
                observed=observed or "",
                happened=happened,
                action=action.replace(poolhealth.NODE_PLACEHOLDER, self.node.name),
                verdict=message)
        return message

    async def _emit_pool_message(self, level: str, name: str, message: str) -> None:
        """Deliver one pool message at the level it earned: warn/alert mirror ``drive_check``."""
        if level == poolhealth.LEVEL_ALERT:
            self.log.error(message)
            await self.bot.alert(
                title=f"Database pool {name} on node {self.node.name} is critical!",
                message=message)
        elif level == poolhealth.LEVEL_WARN:
            self.log.warning(message)
            await self.bot.audit(message)
        else:
            self.log.info(message)
            await self.bot.audit(message)

    def stat_pools(self) -> list[tuple[str, Any]]:
        """The ``(name, pool)`` pairs present on this node, each written as its own row.

        A pool the node does not hold is absent, never a zero row: a single-database install has no
        ``cpool`` and a process without the webservice has no ``WebServicePool``.
        """
        present: list[tuple[str, Any]] = []
        seen: list[Any] = []
        for attr, fallback in (('pool', 'SyncPool'), ('apool', 'AsyncPool'),
                               ('cpool', 'ClusterPool')):
            pool = getattr(self.node, attr, None)
            if pool is None or any(pool is known for known in seen):
                continue
            seen.append(pool)
            present.append((getattr(pool, 'name', None) or fallback, pool))
        # the webservice's own pool lives in this process; ``pool()`` is ``None`` when it does not run
        try:
            from services.webservice import db_pool
        except ImportError:  # no webservice module in this process: a pool the node does not run
            db_pool = None
        if db_pool is not None:
            try:
                web = db_pool.pool()
            except Exception as ex:  # noqa: BLE001 - a fault here must not cost the other pools' rows
                self.log.debug(f"The webservice pool is not available: {ex}")
                web = None
            if web is not None and not any(web is known for known in seen):
                present.append((getattr(web, 'name', None) or db_pool.POOL_NAME, web))
        return present

    def task_census(self, tasks=None, now: float | None = None) -> str | None:
        """Name the coroutines behind an abnormal live-task count.

        Above ``TASK_CENSUS_FLOOR`` a WARNING carries the total, the delta since the last
        census, the high-water mark and the ``TASK_CENSUS_TOP`` largest groups. Lines are
        rate limited to one per ``TASK_CENSUS_EVERY``, except that a new high-water mark is
        always logged. Dropping back under the floor logs one INFO line.

        Returns the line that was logged, or None when nothing was.
        """
        if tasks is None:
            tasks = asyncio.all_tasks()
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        tasks = [task for task in tasks if task is not current]
        count = len(tasks)
        is_new_high = count > self._census_high
        self._census_high = max(self._census_high, count)
        if now is None:
            now = time.monotonic()
        if count < TASK_CENSUS_FLOOR:
            self._census_last_count = count
            if not self._census_above:
                return None
            self._census_above = False
            self._census_last_logged = now
            line = (f"Task census: back to {count} live tasks (high {self._census_high}), below the "
                    f"{TASK_CENSUS_FLOOR} floor")
            self.log.info(line)
            return line
        if not (is_new_high or self._census_last_logged is None
                or now - self._census_last_logged >= TASK_CENSUS_EVERY):
            return None
        top = ', '.join(f"{name}={hits}" for name, hits in
                        coroutine_counts(tasks).most_common(TASK_CENSUS_TOP))
        line = (f"Task census: {count} live tasks "
                f"({count - self._census_last_count:+d} since last, high {self._census_high}) — {top}")
        self.log.warning(line)
        self._census_above = True
        self._census_last_count = count
        self._census_last_logged = now
        return line

    def _pull_load_params(self, server: Server) -> dict:
        process = cast(ServerImpl, server).process
        pid = process.pid

        # Fetch process resource statistics
        cpu = process.cpu_percent()
        memory = process.memory_full_info()

        io_counters = process.io_counters()

        # Calculate I/O metrics (read_bytes, write_bytes)
        previous_io = self.io_counters.get(pid)  # Get previous I/O counters, if available.
        if previous_io is None:  # If no previous data, assume no I/O activity.
            write_bytes = read_bytes = 0
        else:
            write_bytes = io_counters.write_bytes - previous_io.write_bytes
            read_bytes = io_counters.read_bytes - previous_io.read_bytes

        # Update the stored I/O counters for the current process.
        self.io_counters[pid] = io_counters

        # Network I/O counters (bytes sent/recv logic with batching interval optimization)
        net_io_counters = psutil.net_io_counters(pernic=False)
        if not self.net_io_counters:  # No previous data; assume 0 activity.
            bytes_sent = bytes_recv = 0
        else:
            interval_inverse = 1 / 7200
            bytes_sent = int((net_io_counters.bytes_sent - self.net_io_counters.bytes_sent) * interval_inverse)
            bytes_recv = int((net_io_counters.bytes_recv - self.net_io_counters.bytes_recv) * interval_inverse)

        # Update the stored network I/O counters.
        self.net_io_counters = net_io_counters

        return {
            "command": "serverLoad",
            "cpu": cpu,
            "mem_total": memory.vms,
            "mem_ram": memory.rss,
            "read_bytes": read_bytes,
            "write_bytes": write_bytes,
            "bytes_recv": bytes_recv,
            "bytes_sent": bytes_sent,
            "server_name": server.name,
        }

    async def serverload(self):
        async def process_server(server):
            if server.is_remote or server.status not in [Status.RUNNING, Status.PAUSED]:
                return
            elif not server.process or not server.process.is_running():
                self.log.warning(f"DCSServerBot is not attached to a DCS.exe or DCS_Server.exe process on "
                                 f"server {server.name}, skipping server load gathering.")
                return

            try:
                # Offload `_pull_load_params` to a thread (CPU-bound operation)
                load_params = await asyncio.to_thread(self._pull_load_params, server)
                await self.bus.send_to_node(load_params)
            except (psutil.AccessDenied, PermissionError):
                self.log.debug(
                    f"Server {server.name} was not started by the bot, skipping server load gathering."
                )
            except psutil.NoSuchProcess:
                self.log.debug(
                    f"Server {server.name} died, skipping server load gathering."
                )

        tasks = [process_server(server) for server in self.bus.servers.values()]
        # run in parallel but ignore the exceptions
        await utils.run_parallel_nofail(*tasks)

    @staticmethod
    def convert_bytes(size_bytes: int) -> str:
        scales = ('B', 'KB', 'MB', 'GB', 'TB')
        if size_bytes == 0:
            return "0 B"
        idx = 0
        while size_bytes >= 1024 and idx < len(scales) - 1:
            size_bytes /= 1024.0
            idx += 1
        return f"{size_bytes:.2f} {scales[idx]}"

    async def drive_check(self):
        config = {
            "warn": 10,
            "alert": 5,
            "message": "Available space on drive {drive} has dropped below {pct}%!\n"
                       "Only {bytes_free} out of {bytes_total} free."
        } | self.get_config().get('thresholds', {}).get('Drive', {})
        for drive in self.space_warning_sent.keys():
            total, free = utils.get_drive_space(drive)
            warn_pct = config['warn'] / 100
            alert_pct = config['alert'] / 100
            if free < total * alert_pct:
                if not self.space_alert_sent[drive]:
                    message = config['message'].format(
                        drive=drive,
                        pct=config['alert'],
                        bytes_free=self.convert_bytes(free),
                        bytes_total=self.convert_bytes(total)
                    )
                    self.log.error(message)
                    await self.bot.alert(
                        title=f"Your DCS drive on node {self.node.name} is running out of space!",
                        message=message
                    )
                    self.space_alert_sent[drive] = True
            elif free < total * warn_pct:
                if not self.space_warning_sent[drive]:
                    message = config['message'].format(
                        drive=drive,
                        pct=config['warn'],
                        bytes_free=self.convert_bytes(free),
                        bytes_total=self.convert_bytes(total)
                    )
                    self.log.warning(message)
                    await self.bot.audit(f"**Your DCS drive on node {self.node.name} is running out of space!**\n"
                                          f"{message}")
                    self.space_warning_sent[drive] = True

    async def ip_check(self):
        current_ip = await utils.get_public_ip()
        if current_ip != self.node.public_ip:
            config = self.get_config()
            if config.get('ignore_ip_changes', False):
                await self.bot.audit(f"Your public IP has changed on node {self.node.name}! "
                                     f"Ignoring based on your configuration.")
                return

            # public IP has changed, shutdown all servers
            message = self.get_config().get('messages', {}).get(
                'ip_change', 'Server is being restarted due to an IP change')
            async with ServerMaintenanceManager(self.node, message=message):
                self.node._public_ip = current_ip

    @tasks.loop(minutes=1.0)
    async def monitoring(self):
        try:
            # Run `check_popups` only on Windows
            if sys.platform == 'win32':
                await self.check_popups()

            tasks = [
                self.heartbeat(),
                self.drive_check()
            ]

            if 'monitoring' in self.node.plugins:
                tasks.append(self.serverload())

            if self.node.locals.get('nodestats', True):
                tasks.append(self.nodestats())

            # check every 10 mins for IP changes if there is no public_ip set
            if not self.node.locals.get('public_ip') and self.monitoring._current_loop % 10 == 0:
                tasks.append(self.ip_check())

            # Run all tasks concurrently
            await asyncio.gather(*tasks)
            self.task_census()
        except Exception as ex:
            self.log.exception(ex)

    @monitoring.before_loop
    async def before_loop(self):
        if self.node.master and self.bot and self.bot.bot:
            await self.bot.bot.wait_until_ready()

    @tasks.loop(hours=12)
    async def time_sync(self):
        if sys.platform == 'win32':
            try:
                # noinspection PyUnresolvedReferences
                retval = ctypes.windll.shell32.ShellExecuteW(None, "runas", 'w32tm', '/resync', None, 1)
                if retval > 31:
                    self.log.info("- Windows time synced.")
                else:
                    self.log.info(f"- Windows time NOT synced, errorcode: {retval}")
            except OSError as ex:
                if ex.winerror == 740:
                    self.log.error("You need to disable User Access Control (UAC), "
                                   "to use the automated time sync.")
                raise
        else:
            # not implemented for UNIX
            pass

