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
from collections import Counter
from datetime import datetime, timezone
from discord.ext import tasks
from typing import cast

from ..servicebus import ServiceBus
from ..bot import BotService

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
        try:
            pstats: dict = self.apool.get_stats()
            async with self.apool.connection() as conn:
                await conn.execute("""
                    INSERT INTO nodestats (
                        node, pool_available, requests_queued, requests_wait_ms, dcs_queue, asyncio_queue
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (self.node.name,
                      pstats.get('pool_available', 0),
                      pstats.get('requests_queued', 0),
                      pstats.get('requests_wait_ms', 0),
                      sum(x.qsize() for x in bus.udp_server.message_queue.values()),
                      len(asyncio.all_tasks(self.bus.loop))
                ))
            self.apool.pop_stats()
        except psycopg_pool.PoolClosed:
            pass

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

