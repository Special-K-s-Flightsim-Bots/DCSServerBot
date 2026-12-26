from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import luadata
import os
import pkgutil
import psutil
import queue
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import traceback

if sys.platform == 'win32':
    import win32con
    import win32gui
    import win32process

from contextlib import suppress
from copy import deepcopy
from core import utils, Server
from core.const import MAX_SAFE_INTEGER
from core.extension import InstallableExtension
from core.data.dataobject import DataObjectFactory
from core.data.const import (MISSION_DELETE_LOADING_REFUSAL, MISSION_LIST_BUSY_REFUSAL,
                             MISSION_LIST_BUSY_STATES, Status, Channel, Coalition)

from core.data.node import UploadStatus
from core.data.resource_window import ResourceWindows
from core.extension import Extension, InstallException
from core.mizfile import MizFile
from core.process import ProcessManager
from core.services import ServiceRegistry
from core.utils.helper import cache_with_expiration
from core.utils.performance import performance_log
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from psycopg.errors import UndefinedTable
from typing import TYPE_CHECKING, Any, Iterable
from typing_extensions import override
from watchdog.events import (FileSystemEventHandler, DirCreatedEvent, FileCreatedEvent, DirDeletedEvent,
                             FileDeletedEvent, DirMovedEvent, FileMovedEvent)
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver
from watchdog.observers.polling import PollingObserver

from core.utils.yaml_helper import new_yaml

if TYPE_CHECKING:
    from core import Instance
    from services.bot import DCSServerBot

DEFAULT_EXTENSIONS = {
    "LogAnalyser": {},
    "Cloud": {}
}

#: The busy windows (``MISSION_LIST_BUSY_STATES``) and the one refusal wording
#: (``MISSION_LIST_BUSY_REFUSAL``) live in :mod:`core.data.const`, imported above and re-exported in
#: ``__all__`` for the callers that name them from this module.

__all__ = ["ServerImpl", "RenameError", "PortConflictError", "ResourceInUseError", "ServerAlreadyRunningError",
           "MISSION_LIST_BUSY_STATES", "MISSION_LIST_BUSY_REFUSAL", "MISSION_DELETE_LOADING_REFUSAL"]


class ServerAlreadyRunningError(Exception):
    """Startup refused because this instance's own DCS process is already up, or still starting.

    Distinct from :class:`PortConflictError` on purpose: nothing is contested and nobody else holds
    anything - the port is this instance's own, held by the process that is serving it. The operator's
    next move is to look at the server, not at another cluster's nodes.yaml, so the message says which
    status the instance was in. Raised by :meth:`ServerImpl.startup` (``_assert_ports_free``).
    """


class PortConflictError(Exception):
    """Startup refused because a port this component needs is already taken on this machine.

    Raised BEFORE the process touches an installation or writes a config file, so the caller can
    report it and the node keeps running. A port taken by a *second bot cluster on the same PC* is
    the case this exists for: DCS either fails to bind or, being UDP, binds anyway and loses the
    traffic, and the user sees a server that never comes up rather than a conflict. Raised by
    :meth:`ServerImpl.startup`.
    """


class ResourceInUseError(Exception):
    """Startup refused because the DCS installation this server runs on is being taken down by another cluster.

    The case this exists for: several clusters share one installation on a hoster's machine, and an update stops every
    server on it. A start that slips in mid-update corrupts the installation — and the cluster being updated is not the
    one that would notice. Carries what the operator needs: which resource, who holds it, and what the window may stop.
    Raised before the process touches the installation. Raised by :meth:`ServerImpl.startup`.
    """


class RenameError(Exception):
    """A rename that must NOT proceed — a collision, or a reserved / empty target name.

    Raised BEFORE anything is written or re-keyed, so a caller that catches it can trust that
    ``servers.yaml``, the database rename, the cluster registry (``ServiceBus.servers``) and the
    extension ``rename_server`` hooks are all untouched — a refusal, not a failure halfway through.
    Raised by :meth:`ServerImpl.rename` and, defensively, by ``ServiceBus.rename_server``.
    """


class MissionFileSystemEventHandler(FileSystemEventHandler):
    """Feeds new and deleted ``.miz``/``.sav`` files into the server's mission list.

    The watchdog callbacks do nothing but turn an event into a path and hand it to the worker: the
    stability wait can take minutes on a slow share, and blocking the observer's emitter thread for
    it would delay every other event by the same amount.

    A path is in ``_queued`` from the moment it is accepted until the worker is done with it, so a
    burst of duplicate notifications for one file adds it once.
    """

    DEBOUNCE_WINDOW = 2.0           # seconds
    TEMP_SUFFIXES = ('.tmp', '.part', '.swp', '~')
    IGNORE_PREFIX = '.'             # hidden files
    STABLE_SAMPLE = 0.5             # seconds between two size samples

    def __init__(self, server, loop, stable_timeout: float = 60.0):
        super().__init__()
        self.server = server
        self.log = server.log
        self.loop = loop
        self.stable_timeout = stable_timeout
        self.deleted: dict[str, int] = {}
        self._seen: dict[str, float] = {}
        self._queued: set[str] = set()
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._worker = threading.Thread(target=self._work, name=f'autoscan-{server.name}', daemon=True)
        self._worker.start()

    def stop(self):
        self._stopped.set()
        self._queue.put(None)
        self._worker.join(timeout=5)

    def _is_debounced(self, path):
        now = time.monotonic()
        last = self._seen.get(path, 0)
        if now - last < self.DEBOUNCE_WINDOW:
            return True
        self._seen[path] = now
        return False

    def _is_valid_mission_file(self, path):
        name = os.path.basename(path)
        if name.startswith(self.IGNORE_PREFIX):
            return False
        if any(name.endswith(suf) for suf in self.TEMP_SUFFIXES):
            return False
        return path.endswith('.miz') or path.endswith('.sav')

    # ----------------------------------------------------------------------
    # Watchdog callbacks: a path in, nothing else
    # ----------------------------------------------------------------------
    def on_created(self, event: DirCreatedEvent | FileCreatedEvent) -> None:
        if not event.is_directory:
            self._handle_created(event.src_path)

    def on_deleted(self, event: DirDeletedEvent | FileDeletedEvent) -> None:
        if not event.is_directory:
            self._handle_deleted(event.src_path)

    def on_moved(self, event: DirMovedEvent | FileMovedEvent) -> None:
        # a rename leaves the old name behind and arrives under the new one
        if not event.is_directory:
            self._handle_deleted(event.src_path)
            self._handle_created(event.dest_path)

    # ----------------------------------------------------------------------
    # Core handlers
    # ----------------------------------------------------------------------
    def _schedule(self, coro, *, what: str, path: str) -> None:
        """Run one mission write on the bot's loop, reporting a refusal instead of raising."""
        asyncio.run_coroutine_threadsafe(self._apply(coro, what=what, path=path), self.loop)

    async def _apply(self, coro, *, what: str, path: str) -> None:
        """Await *coro* and answer a refusal with one log line — never with a raise.

        A refusal means the file event could not be applied while the server was busy. It must not
        reach the observer: a raise in a watchdog callback kills the subscription, and only a
        restart restores it. A raise inside a scheduled future is never seen at all.
        """
        try:
            await coro
        except RuntimeError as ex:
            self.log.info("Autoscan: the %s of %s on server %s was refused: %s",
                          what, path, self.server.name, ex)

    def _handle_created(self, path: str | bytes) -> None:
        path = os.fsdecode(os.path.normpath(path))
        if not self._is_valid_mission_file(path):
            return
        with self._lock:
            if path in self._queued or self._is_debounced(path):
                return
            self._queued.add(path)
        self._queue.put(path)

    def _handle_deleted(self, path: str | bytes) -> None:
        path = os.fsdecode(os.path.normpath(path))
        if not self._is_valid_mission_file(path):
            return
        missions = self.server.settings['missionList']
        if utils.logical_mission_path(str(path)) == path:
            secondary = os.path.join(os.path.dirname(path), '.dcssb', os.path.basename(path))
            if secondary in missions:
                path = secondary
        with self._lock:
            if path not in missions:
                self.log.debug(f"Mission file {path} got deleted from disk.")
                return
            idx = missions.index(path) + 1
            self.deleted[path] = idx
        self._schedule(self.server.deleteMission(idx), what="delete", path=path)
        self.log.info(f"=> Mission {os.path.basename(path)[:-4]} deleted from server {self.server.name}.")

    # ----------------------------------------------------------------------
    # Worker: one file at a time, off the emitter thread
    # ----------------------------------------------------------------------
    def _work(self):
        while True:
            path = self._queue.get()
            try:
                if path is None or self._stopped.is_set():
                    return
                self._add_pending(path)
            except Exception as ex:
                # the worker outlives one bad file: a raise here would stop autoscan for good
                self.log.exception(ex)
            finally:
                if path is not None:
                    with self._lock:
                        self._queued.discard(path)
                    self._queue.task_done()

    def _add_pending(self, path: str) -> None:
        if not self._wait_for_stable_file(path):
            if not self._stopped.is_set():
                self.log.warning(f"File {path} never stabilized – skipping.")
            return
        with self._lock:
            idx = self.deleted.pop(path, None)
        if idx is not None:
            self._schedule(self.server.addMission(path, idx=idx), what="add", path=path)
        else:
            self._schedule(self.server.addMission(path), what="add", path=path)
        self.log.info(f"=> New mission {os.path.basename(path)[:-4]} added to server {self.server.name}.")

    def _wait_for_stable_file(self, path: str) -> bool:
        """True once *path* stops growing, False once it vanished or kept growing past the budget."""
        start = time.monotonic()
        try:
            size = os.path.getsize(path)
        except FileNotFoundError:
            return False
        while time.monotonic() - start < self.stable_timeout:
            time.sleep(self.STABLE_SAMPLE)
            if self._stopped.is_set():
                return False
            try:
                new_size = os.path.getsize(path)
            except FileNotFoundError:
                return False
            if new_size == size:
                return True
            size = new_size
        return False


def create_observer(polling: bool, poll_interval: float) -> BaseObserver:
    """A polling observer where the OS cannot report changes reliably, the native one otherwise."""
    return PollingObserver(timeout=poll_interval) if polling else Observer()


@dataclass
@DataObjectFactory.register()
class ServerImpl(Server):
    bot: DCSServerBot | None = field(compare=False, init=False, repr=False, default=None)
    event_handler: MissionFileSystemEventHandler | None = field(compare=False, repr=False, default=None)
    observer: BaseObserver | None = field(compare=False, repr=False, default=None)
    observer_mode: str | None = field(compare=False, repr=False, default=None)
    process: psutil.Process | None = field(default=None, repr=False, compare=False)

    @override
    def __post_init__(self):
        super().__post_init__()
        self.is_remote = False
        self.transport = None
        self._lock = asyncio.Lock()
        with self.pool.connection() as conn:
            conn.execute("""
                INSERT INTO servers (server_name) 
                VALUES (%s) 
                ON CONFLICT (server_name) DO NOTHING
            """, (self.name, ))
            cursor = conn.execute("""
                SELECT maintenance FROM servers WHERE server_name = %s
            """, (self.name, ))
            row = cursor.fetchone()
            if row:
                self._maintenance = row[0]
        # A threading exit hook, not atexit: threading._shutdown() joins the observer's non-daemon
        # threads BEFORE it runs the atexit handlers, so an atexit stopper is reached only after
        # the join that is waiting for it — the process then never exits.
        threading._register_atexit(self.stop_observer)  # type: ignore[attr-defined]

    @override
    async def reload(self):
        self.locals = self.read_locals()
        if self.locals.get(self.name) is None and self.name != 'n/a':
            self.log.warning(f'No configuration found for server "{self.name}" in servers.yaml!')

        self._channels.clear()
        self._options = None
        self._settings = None
        self._prepare()

    @override
    async def get_missions_dir(self) -> str:
        return self.instance.missions_dir

    @override
    @property
    def settings(self) -> dict:
        if not self._settings:
            path = os.path.join(self.instance.home, 'Config', 'serverSettings.lua')
            self._settings = utils.SettingsDict(self, path, 'cfg')
            # if someone managed to destroy the mission list, fix it...
            if 'missionList' not in self._settings:
                self._settings['missionList'] = []
                self._settings['listStartIndex'] = self.settings['current'] = 0
            elif isinstance(self._settings['missionList'], dict):
                self._settings['missionList'] = list(self._settings['missionList'].values())
        return self._settings

    @override
    @property
    def options(self) -> dict:
        if not self._options:
            path = os.path.join(self.instance.home, 'Config', 'options.lua')
            self._options = utils.SettingsDict(self, path, 'options')
            # make sure the most important settings are there
            self._options.setdefault("graphics", {}).update({"visibRange": "High"})
            self._options.setdefault("plugins", {})
            self._options.setdefault("difficulty", {})
            self._options.setdefault("miscellaneous", {"autologin": True})
        return self._options

    @override
    def set_instance(self, instance: Instance):
        self._instance = instance
        self.locals |= self.instance.locals
        self._prepare()

    def start_observer(self):
        mode, detail = self._resolve_observer_mode()
        if self.observer:
            if self.observer_mode == mode:
                return
            # the configured mode changed under a running observer (a reload): rebuild it
            self.stop_observer()
        self.event_handler = MissionFileSystemEventHandler(
            self, asyncio.get_event_loop(), stable_timeout=self._seconds('autoscan_stable_timeout', 60.0))
        self.observer = create_observer(mode == 'polling', self._seconds('autoscan_poll_interval', 3.0))
        self.observer_mode = mode
        self.enable_autoscan()
        self.observer.start()
        self.log.info(f'  => {self.name}: autoscan observer = {mode} ({detail}).')

    def stop_observer(self):
        if self.observer:
            self.disable_autoscan()
            self.observer.stop()
            self.observer.join(timeout=10)
            self.observer = None
            self.observer_mode = None
            if self.event_handler:
                self.event_handler.stop()
                self.event_handler = None

    def _resolve_observer_mode(self) -> tuple[str, str]:
        """The observer mode to run, plus the clause the startup log line states it with."""
        mode = str(self.locals.get('autoscan_observer', 'auto')).strip().lower()
        if mode not in ('auto', 'notify', 'polling'):
            self.log.warning(f'  => {self.name}: unknown autoscan_observer "{mode}", falling back to auto.')
            mode = 'auto'
        if mode != 'auto':
            return mode, 'configured'
        missions_dir = self.instance.missions_dir if self.instance else ''
        if not missions_dir:
            return 'notify', 'no missions directory configured'
        remote, resolved = utils.is_remote_path(missions_dir)
        return ('polling' if remote else 'notify'), f'missions dir {resolved} is {"remote" if remote else "local"}'

    def _seconds(self, key: str, default: float) -> float:
        try:
            return float(self.locals.get(key, default))
        except (TypeError, ValueError):
            self.log.warning(f'  => {self.name}: {key} is not a number, using {default:g}s.')
            return default

    def enable_autoscan(self):
        if self.observer and self.event_handler and not self.observer.emitters:
            self.observer.schedule(self.event_handler, self.instance.missions_dir, recursive=True)
            self.log.info(f'  => {self.name}: Auto-scanning for new miz files in Missions-folder enabled.')

    def disable_autoscan(self):
        if self.observer and self.observer.emitters:
            self.observer.unschedule_all()
            self.log.info(f'  => {self.name}: Auto-scanning for new miz files in Missions-folder disabled.')

    def _init_mission_list(self):
        # make sure all missions in the directory are in the mission list ...
        directory = Path(self.instance.missions_dir)
        missions = self.settings['missionList']
        i: int = 0
        for file in directory.rglob('*.miz'):
            if utils.logical_mission_path(str(file)) != os.path.normpath(str(file)):
                continue
            secondary = os.path.join(os.path.dirname(file), '.dcssb', os.path.basename(file))
            if str(file) not in missions and secondary not in missions:
                missions.append(str(file))
                i += 1
        # make sure the list is written to serverSettings.lua
        self.settings['missionList'] = missions
        if i:
            self.log.info(f"  => {self.name}: {i} missions auto-added to the mission list")

    def _make_missions_unique(self):
        """
        Remove duplicate mission paths from ``self._settings['missionList']``,
        normalising each path and preserving the original order.

        Also update ``listStartIndex`` (1‑based) and ``current`` so that they point to
        the (new) current mission, if necessary.
        """

        # Bail out early if we have no idea what the current file is
        current_mission = self._get_current_mission_file()
        if not current_mission:
            return

        # ------------------------------------------------------------------
        # Normalise every path once and build a list that keeps only the
        # first occurrence of each unique path.
        # ------------------------------------------------------------------
        raw_list = self._settings.get('missionList', [])
        normed_paths = [os.path.normpath(p) for p in raw_list]
        unique_list = list(dict.fromkeys(normed_paths))  # py3.7+ guarantees order

        self._settings['missionList'] = unique_list

        # ------------------------------------------------------------------
        # Normalise the current mission path before looking it up.
        # (This also fixes case‑sensitivity on Windows.)
        # ------------------------------------------------------------------
        norm_current = os.path.normpath(current_mission)

        try:
            new_start = unique_list.index(norm_current)
        except ValueError:  # current mission no longer in the list
            new_start = 0

        # --------------------------
        # Store the new start index.
        # --------------------------
        self._settings['listStartIndex'] = self._settings['current'] = new_start + 1

    async def _load_mission_list(self):
        try:
            data = await self.send_to_dcs_sync({"command": "listMissions"}, timeout=60)
            online_mission_list = [os.path.normpath(x) for x in data['missionList']]
            offline_mission_list = await self.getMissionList()
            if online_mission_list != offline_mission_list:
                for m in set(offline_mission_list) - set(online_mission_list):
                    self.log.warning(f"Removed non-existing/unsupported mission from the list: {m}")
                self.settings['missionList'] = online_mission_list
        except (TimeoutError, asyncio.TimeoutError):
            pass

    @override
    def set_status(self, status: Status | str):
        if isinstance(status, str):
            new_status = Status(status)
        else:
            new_status = status
        if new_status != self._status:
            # make sure the mission list is tidy on the first start
            if self._status == Status.UNREGISTERED and status == Status.SHUTDOWN:
                if self.locals.get('autoscan', False):
                    self._init_mission_list()
                self._make_missions_unique()
            elif self._status in [Status.UNREGISTERED, Status.LOADING] and new_status in [Status.RUNNING, Status.PAUSED]:
                # only check the mission list if we started that server
                if self._status == Status.LOADING:
                    if self.locals.get('validate_missions', True):
                        asyncio.create_task(self._load_mission_list())
                asyncio.create_task(self.init_extensions())
                asyncio.create_task(self._startup_extensions())
            elif self._status in [Status.RUNNING, Status.PAUSED, Status.SHUTTING_DOWN] and new_status in [Status.STOPPED, Status.SHUTDOWN]:
                asyncio.create_task(self._shutdown_extensions())
            super().set_status(status)

    @override
    async def update_channels(self, channels: dict[str, int]) -> None:
        config_file = os.path.join(self.node.config_dir, 'servers.yaml')
        with open(config_file, mode='r', encoding='utf-8') as infile:
            config = new_yaml().load(infile)
        # PRESERVE the keys this write does not name: merge onto the FILE's current map, not an
        # in-memory copy (which can be stale after a hand-edit) and not the partial map a caller hands
        # in (the Discord editor sends only the rows it shows). A key absent from ``channels`` keeps
        # whatever the file holds; only the keys named here are overwritten.
        entry = config[self.name]
        current = entry.get('channels')
        current = dict(current) if isinstance(current, dict) else {}
        current.update(channels)
        entry['channels'] = current
        with open(config_file, mode='w', encoding='utf-8') as outfile:
            new_yaml().dump(config, outfile)
        self.locals.setdefault('channels', {}).update(channels)
        self._channels.clear()

    def _install_luas(self):
        dcs_path = os.path.join(self.instance.home, 'Scripts')
        if not os.path.exists(dcs_path):
            os.mkdir(dcs_path)
        ignore = None
        bot_home = os.path.join(dcs_path, 'net', 'DCSServerBot')
        if os.path.exists(bot_home):
            self.log.debug('  - Updating Hooks ...')
            utils.safe_rmtree(bot_home)
            ignore = shutil.ignore_patterns('DCSServerBotConfig.lua.tmpl')
        else:
            self.log.debug('  - Installing Hooks ...')
        shutil.copytree('Scripts', dcs_path, dirs_exist_ok=True, ignore=ignore)
        try:
            admin_channel = self.channels.get(Channel.ADMIN)
            if not admin_channel:
                data = new_yaml().load(Path(os.path.join(self.node.config_dir, 'services', 'bot.yaml')))
                admin_channel = data.get('channels', {}).get('admin', -1)
            with open(os.path.join('Scripts', 'net', 'DCSServerBot', 'DCSServerBotConfig.lua.tmpl'), mode='r',
                      encoding='utf-8') as template:
                with open(os.path.join(bot_home, 'DCSServerBotConfig.lua'), mode='w', encoding='utf-8') as outfile:
                    for line in template.readlines():
                        line = utils.format_string(line, node=self.node, instance=self.instance, server=self,
                                                   admin_channel=admin_channel)
                        outfile.write(line)
        except KeyError as k:
            self.log.error(f'! You must set a value for {k}. See README for help.')
            raise k
        except Exception as ex:
            self.log.exception(ex)
        self.log.debug(f"  - Installing Plugin luas into {self.instance.name} ...")
        for plugin_name in self.node.plugins:
            self._install_plugin(plugin_name)
        self.log.debug(f'  - Luas installed into {self.instance.name}.')

    def _merge_coalition_users(self):
        filename = Path(self.instance.home) / 'Config' / 'multiplayerCoalitionBlockerUsersList.lua'
        if filename.exists():
            data = luadata.unserialize(filename.read_text(encoding='utf-8'), 'utf-8') or {}
        else:
            data = {}
        lock_time = self.locals['coalitions'].get('lock_time', '1 day')
        try:
            with self.pool.connection() as conn:
                for row in conn.execute(f"""
                    SELECT player_ucid, coalition, coalition_join FROM coalitions 
                    WHERE server_name = %s
                    AND coalition_join > (NOW() AT TIME ZONE 'UTC' - interval '{lock_time}')
                """, (self.name, )):
                    if row[0] not in data:
                        data[row[0]] = {
                            "side": 1 if row[1] == 'red' else 2,
                            "joinTime": int(row[2].replace(tzinfo=timezone.utc).astimezone().timestamp())
                        }
        except UndefinedTable:
            # Can happen on fresh bot installations
            self.log.debug("Coalitions table not there yet. Ignoring.")
            pass
        with filename.open('w', encoding='utf-8') as outfile:
            outfile.write("usersTable = " + luadata.serialize(data, 'utf-8', indent='\t', indent_level=0))

    def _prepare(self):
        settings = self.settings
        stated = utils.stated_server_name(settings,
                                          clean_parse=not getattr(settings, 'used_fallback_parser', False))
        if stated is None and settings.get('name') != self.name:
            self.log.warning(f"Server {self.name}: serverSettings.lua states no usable name, restoring it.")
            settings['name'] = self.name
        # enable persistence
        if not self.settings.get('advanced'):
            self.settings['advanced'] = {}
        if not self.settings['advanced'].get('sav_autosave', False):
            self.settings['advanced']['sav_autosave'] = True
        if 'coalitions' in self.locals:
            lock_time = utils.pg_interval_to_seconds(self.locals['coalitions'].get('lock_time', '1 day'))
            self.settings['advanced'] |= {
                'enable_coalition_join_cooldown': True,
                'coalition_join_cooldown_save': True,
                'coalition_join_cooldown_seconds': lock_time
            }
            self._merge_coalition_users()
        else:
            self.settings['advanced'] |= {
                'enable_coalition_join_cooldown': False
            }
        if 'serverSettings' in self.locals:
            for key, value in self.locals['serverSettings'].items():
                if key == 'advanced':
                    self.settings['advanced'].update(value)
                else:
                    self.settings[key] = value
        self._install_luas()
        # enable autoscan for missions changes
        if self.locals.get('autoscan', False):
            self.start_observer()

    def _get_current_mission_file(self) -> str | None:
        # The mission DCS last reported is only usable while the file is still there: it can be
        # replaced, renamed or deleted while the server is down, and a crash or a forced shutdown
        # keeps ``current_mission`` alive. Handing a dead path to a caller fails on its first copy.
        filename = self.current_mission.filename if self.current_mission else None
        if filename and not os.path.exists(filename):
            self.log.warning(f"Current mission {filename} could not be found!")
            filename = None
        if not filename:
            settings = self.settings
            try:
                start_index = int(settings.get('listStartIndex', 1))
            except ValueError:
                start_index = settings['listStartIndex'] = 1
            if settings['missionList'] and start_index <= len(settings['missionList']):
                filename = settings['missionList'][start_index - 1]
            if not filename or not os.path.exists(filename):
                for idx, filename in enumerate(settings['missionList']):
                    if os.path.exists(filename):
                        settings['listStartIndex'] = idx + 1
                        break
                    else:
                        self.log.warning(f"Non-existent mission {filename} in your missionList!")
                else:
                    filename = None
        return os.path.normpath(filename) if filename else None

    @override
    async def get_current_mission_file(self) -> str | None:
        return self._get_current_mission_file()

    @override
    async def get_current_mission_theatre(self) -> str | None:
        filename = await self.get_current_mission_file()
        if filename:
            miz = await asyncio.to_thread(MizFile, filename)
            return miz.theatre
        return None

    def serialize(self, message: dict):
        def _serialize_value(value: Any) -> Any:
            if isinstance(value, bool):
                return value
            elif isinstance(value, int):
                return value if value < MAX_SAFE_INTEGER else str(value)
            elif isinstance(value, Enum):
                return value.value
            elif isinstance(value, dict):
                return self.serialize(value)
            elif isinstance(value, list):
                return [_serialize_value(x) for x in value]
            return value

        for key, value in message.items():
            message[key] = _serialize_value(value)
        return message

    async def _ensure_transport(self):
        if self.transport:
            return
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: asyncio.DatagramProtocol(),
            remote_addr=("127.0.0.1", int(self.port)),
            local_addr=("0.0.0.0", 0),
        )

    @override
    async def send_to_dcs(self, message: dict) -> None:
        # As Lua does not support large numbers, convert them to strings
        message = self.serialize(deepcopy(message))
        msg = json.dumps(message)
        self.log.debug(f"HOST->{self.name}: {msg}")
        await self._ensure_transport()
        self.transport.sendto(msg.encode("utf-8"))

    def _servers_yaml_keys(self) -> list[str]:
        """The top-level keys of ``servers.yaml`` (the configured servers), or ``[]``.

        Read-only and best-effort: a missing node config dir, a missing file or an unreadable one
        yields ``[]``, so the collision guard falls back to the live registry alone.
        """
        config_dir = getattr(self.node, 'config_dir', None)
        if not config_dir:
            return []
        filename = os.path.join(config_dir, 'servers.yaml')
        if not os.path.exists(filename):
            return []
        try:
            data = new_yaml().load(Path(filename).read_text(encoding='utf-8'))
        except Exception:
            return []
        return [str(key) for key in data.keys()] if isinstance(data, dict) else []

    def _rename_refusal(self, new_name: Any) -> str | None:
        """Why *new_name* cannot be this server's name, or ``None`` when it can (see ``RenameError``).

        Three refusals, all decided BEFORE anything is written:

        * an EMPTY name (``None``, a non-string, or whitespace only);
        * the RESERVED sentinel ``n/a`` — the code's "unnamed" marker, which takes ``rename``'s
          no-rollback path;
        * a COLLISION with a DIFFERENT server, read from both the fleet registry (``bus.servers``, the
          live entry ``ServiceBus.rename_server`` would clobber) and the KEYS of ``servers.yaml`` (a
          key held by a different entry would leave a half-renamed server).

        Case is folded: ``SRS-1`` and ``srs-1`` name ONE server. The server's OWN name is never a
        collision, so a same-name Save (and the auto-rename in ``ServiceBus.register_server``) still
        goes through.
        """
        if not isinstance(new_name, str) or not new_name.strip():
            return 'A server name must not be empty.'
        folded = new_name.strip().casefold()
        if folded == 'n/a':
            return f'Server name "{new_name}" is reserved and cannot be used.'
        own = str(self.name or '').casefold()
        if folded == own:
            return None
        registry = getattr(getattr(self, 'bus', None), 'servers', None) or {}
        for other in registry.values():
            if other is None or other is self:
                continue
            other_name = str(getattr(other, 'name', '') or '')
            if other_name and other_name.casefold() == folded:
                return f'Server name "{new_name}" is already used by server "{other_name}".'
        for key in self._servers_yaml_keys():
            if key.casefold() == own:
                continue
            if key.casefold() == folded:
                return f'Server name "{new_name}" is already used by server "{key}".'
        return None

    @override
    async def rename(self, new_name: str, update_settings: bool = False) -> None:
        def update_config(old_name: str | None, new_name: str, update_settings: bool = False):
            # update servers.yaml
            filename = os.path.join(self.node.config_dir, 'servers.yaml')
            if os.path.exists(filename):
                data = new_yaml().load(Path(filename).read_text(encoding='utf-8'))
                # proper rename
                if old_name in data and new_name not in data:
                    data[new_name] = data.pop(old_name)
                # new added server
                elif not old_name:
                    data[new_name] = {}
                with open(filename, mode='w', encoding='utf-8') as outfile:
                    new_yaml().dump(data, outfile)
            # update serverSettings.lua if requested
            if update_settings:
                self.settings['name'] = new_name

        async def update_database(old_name: str | None, new_name: str):
            # rename the server in the database
            async with self.apool.connection() as conn:
                await conn.execute("UPDATE servers SET server_name = %s WHERE server_name = %s",
                                   (new_name, old_name or 'n/a'))
                if not old_name:
                    await conn.execute("UPDATE instances SET server_name = %s WHERE instance = %s",
                                       (new_name, self.instance.name))

        async def update_cluster(new_name: str):
            # only the master can take care of a cluster-wide rename
            if self.node.master:
                await self.node.rename_server(self, new_name)
            else:
                await self.bus.send_to_node_sync({
                    "command": "rpc",
                    "object": "Node",
                    "method": "rename_server",
                    "params": {
                        "server": self.name or 'n/a',
                        "new_name": new_name
                    }
                })
                self.bus.rename_server(self, new_name)

        # REFUSE a reserved / empty / colliding target BEFORE anything is written or re-keyed, so a
        # refusal leaves no half-state. The guard is typed: ``RenameError``.
        refusal = self._rename_refusal(new_name)
        if refusal:
            raise RenameError(refusal)
        old_name = self.name
        if old_name == 'n/a':
            old_name = None
        try:
            await update_database(old_name, new_name)
            await update_cluster(new_name)
            try:
                # update servers.yaml
                update_config(old_name, new_name, update_settings)
                if old_name:
                    # update extensions
                    for ext in self.extensions.values():
                        ext.rename_server(old_name, new_name)

                self.name = new_name
            except Exception:
                # rollback config
                if old_name:
                    update_config(new_name, old_name, update_settings)
                    await update_cluster(old_name)
                    await update_database(new_name, old_name)
                raise
        except Exception:
            # RE-RAISE: a caller must never be told the rename succeeded when it did not.
            self.log.exception(f"Error during renaming of server {old_name} to {new_name}: ", exc_info=True)
            raise

    async def unlink(self):
        if self.name == 'n/a':
            async with self.apool.connection() as conn:
                await conn.execute("DELETE FROM servers WHERE server_name = 'n/a'")
        self.instance.server = None

    @performance_log()
    def do_startup(self):
        basepath = self.node.installation
        for exe in ['DCS_server.exe', 'DCS.exe']:
            path = os.path.join(basepath, 'bin', exe)
            if os.path.exists(path):
                break
        else:
            raise FileNotFoundError(f"No executable found to start a DCS server in {basepath}!")

        # check if all missions are existing
        missions = []
        try:
            start_mission = os.path.normpath(
                self.settings['missionList'][int(self.settings.get('listStartIndex', 1)) - 1])
        except IndexError:
            start_mission = None
        for mission in self.settings['missionList']:
            _mission = utils.logical_mission_path(mission)
            is_copy = _mission != os.path.normpath(mission)
            # check if the orig file has been updated
            orig = utils.get_orig_file(_mission, create_file=False)
            if orig and os.path.exists(orig) and os.path.exists(mission) and os.path.getmtime(orig) > os.path.getmtime(mission):
                shutil.copy2(orig, _mission)
                missions.append(_mission)
            elif os.path.exists(mission):
                if is_copy and os.path.exists(_mission) and os.path.getmtime(_mission) > os.path.getmtime(mission):
                    shutil.copy2(_mission, mission)
                missions.append(mission)
            else:
                self.log.warning(f"Removing mission {mission} from serverSettings.lua as it could not be found!")
        if len(missions) != len(self.settings['missionList']):
            self.settings['missionList'] = missions
            if start_mission:
                try:
                    idx = missions.index(start_mission) + 1
                except ValueError:
                    idx = 1
                self.settings['listStartIndex'] = self.settings['current'] = idx
            self.log.warning('Removed non-existent missions from serverSettings.lua')
        self.log.debug(r'Launching DCS server with: "{}" --server --norender -w {}'.format(path, self.instance.name))
        try:
            # Old affinity
            affinity = self.locals.get('affinity')
            if isinstance(affinity, str):
                affinity = [int(x.strip()) for x in affinity.split(',')]
            elif isinstance(affinity, int):
                affinity = [affinity]

            # Launch the process
            self.process = ProcessManager().launch_process(
                [exe, '--server', '--norender', '-w', self.instance.name],
                executable=path,
                close_fds=True,
                affinity=affinity,
                min_cores=self.locals.get('auto_affinity', {}).get('min_cores', 1),
                max_cores=self.locals.get('auto_affinity', {}).get('max_cores', 2),
                quality=self.locals.get('auto_affinity', {}).get('quality', 3),
                instance=self.instance.name
            )
            if 'priority' in self.locals:
                self.set_priority(self.locals['priority'])
            self.log.info(f"  => DCS server starting up with PID {self.process.pid}")
        except Exception:
            self.log.error("  => Error while trying to launch DCS!", exc_info=True)
            self.process = None

    def load_extension(self, name: str, config: dict | None = None) -> Extension | None:
        if '.' not in name:
            _extension = f'extensions.{name.lower()}.extension.{name}'
        else:
            _extension = name
        _ext = utils.str_to_class(_extension)
        if not _ext:
            self.log.error(f"Extension {name} could not be found!")
            return None
        if not config:
            config = self.node.locals.get('extensions', {}).get(name, {}) | (
                    DEFAULT_EXTENSIONS | self.locals.get('extensions', {})
            ).get(name, {})
        else:
            config = (self.node.locals.get('extensions', {}).get(name, {}) | config.get('Node', {}) |
                      self.locals.get('extensions', {}).get(name, {}) | config.get('Instance', {}))
        return _ext(self, config)

    @override
    async def init_extensions(self) -> list[str]:
        async with self._lock:
            extensions = DEFAULT_EXTENSIONS | self.locals.get('extensions', {})
            for extension in extensions.keys():
                try:
                    ext = self.extensions.get(extension)
                    if not ext:
                        ext = self.load_extension(extension)
                        if not ext:
                            continue
                        if ext.enabled:
                            self.extensions[extension] = ext
                except InstallException as ex:
                    self.log.error(f"  => Error while loading extension {extension}: {ex} - skipped")
                except Exception as ex:
                    self.log.exception(ex)
            return list(self.extensions.keys())

    @override
    async def prepare_extensions(self):
        async with self._lock:
            installed = []
            for ext in self.extensions.values():
                try:
                    if not ext.is_installed():
                        if await ext.install():
                            installed.append(ext)
                    else:
                        installed.append(ext)
                except Exception:
                    self.log.error(f"  => Unknown error during {ext.name}.install() - skipped.", exc_info=True)
            for ext in installed:
                try:
                    await ext.prepare()
                except InstallException as ex:
                    self.log.error(f"  => Error during {ext.name}.prepare(): {ex} - skipped")
                except Exception:
                    self.log.error(f"  => Unknown error during {ext.name}.prepare() - skipped.", exc_info=True)

    def _minimize(self):
        """
        Minimize the main window of the process represented by
        self.process (a psutil.Process instance).

        If no window is found or the window disappears before the
        message is sent, the call is silently ignored.
        """
        target_pid = self.process.pid

        # ------------------------------------------------------------------
        # 1. Gather all top‑level windows that belong to the target PID
        # ------------------------------------------------------------------
        candidate_windows = []

        def enum_handler(hwnd, _):
            # Skip invisible or child windows – we only care about
            # top‑level windows that belong to the process.
            if not win32gui.IsWindowVisible(hwnd):
                return True

            try:
                _, win_pid = win32process.GetWindowThreadProcessId(hwnd)
            except Exception:
                # Some exotic windows can raise an exception when queried.
                return True

            if win_pid == target_pid:
                title = win32gui.GetWindowText(hwnd)
                candidate_windows.append((hwnd, title))

            return True  # keep enumerating

        win32gui.EnumWindows(enum_handler, None)

        if not candidate_windows:
            self.log.debug("No visible window found for PID %s", target_pid)
            return

        # ------------------------------------------------------------------
        # 2. Pick the “main” window – usually the first one we found.
        # ------------------------------------------------------------------
        hwnd, title = candidate_windows[0]

        # ------------------------------------------------------------------
        # 3. Post the minimize command – only if the handle is still valid
        # ------------------------------------------------------------------
        try:
            if win32gui.IsWindow(hwnd):
                win32gui.PostMessage(hwnd,
                                     win32con.WM_SYSCOMMAND,
                                     win32con.SC_MINIMIZE,
                                     0)
            else:
                self.log.debug("Handle %s no longer refers to a window", hwnd)
        except win32gui.error as exc:
            return

    def set_priority(self, priority: str):
        if priority == 'below_normal':
            self.log.info("  => Setting process priority to BELOW NORMAL.")
            p = psutil.BELOW_NORMAL_PRIORITY_CLASS
        elif priority == 'above_normal':
            self.log.info("  => Setting process priority to ABOVE NORMAL.")
            p = psutil.ABOVE_NORMAL_PRIORITY_CLASS
        elif priority == 'high':
            self.log.info("  => Setting process priority to HIGH.")
            p = psutil.HIGH_PRIORITY_CLASS
        elif priority == 'realtime':
            self.log.warning("  => Setting process priority to REALTIME. Handle with care!")
            p = psutil.REALTIME_PRIORITY_CLASS
        else:
            p = psutil.NORMAL_PRIORITY_CLASS
        self.process.nice(p)

    def _cleanup_sqlite(self):
        try:
            sqlite_path = os.path.join(self.instance.home, 'Config', 'serverdata.sqlite3')
            if not os.path.exists(sqlite_path):
                return
            with sqlite3.connect(sqlite_path) as conn:
                cur = conn.cursor()
                # we need to delete all net sessions regularly to obey the GDPR requirements
                cur.execute("DELETE FROM net_sessions;")
                conn.commit()
                conn.execute("VACUUM;")
                conn.commit()
        except sqlite3.OperationalError:
            pass

    async def _assert_resource_available(self) -> None:
        """Refuse to launch while a maintenance window holds the installation this server runs on.

        At the top of :meth:`startup`, so every path inherits it — cron, the scheduler, voting, the tournament plugin,
        the mission actions and the maintenance manager's own power-on. Spread across the call sites, the one that gets
        missed is the restore.

        Two deliberate non-refusals. A window whose holder has gone silent does **not** refuse: that is the same
        predicate the restore rule uses, and a taker that died must not keep every other cluster dark. An identity that
        cannot be derived does not refuse either — this is a guard, not the correctness guarantee (the shutdown request
        plus ack-and-wait is), and a broken identity must never be what stops servers from starting.
        """
        installation = self.node.installation
        if not installation:
            return
        try:
            identity = utils.ResourceIdentity.of(installation, 'dcs_installation')
        except ValueError as ex:
            self.log.warning(f"Could not identify the installation {installation} as a resource: {ex}")
            return
        window = await ResourceWindows(self.node).state(identity.id)  # type: ignore[arg-type]  # Node declares no
        # cpool; both implementations (NodeImpl, NodeProxy) carry it, and the gate only needs the cluster pool.
        if window and window.holder_live:
            raise ResourceInUseError(
                f"The DCS installation {identity.path} is taken by node '{window.holder_node}' "
                f"(guild {window.holder_guild}) for a {window.action}. Startup refused: while that window is open "
                f"every {window.scope} on this installation stays down, or the {window.action} corrupts it."
            )

    #: A port held by this instance's own DCS process is never waited for: a start request must not contain
    #: a shutdown wait, and a process that is alive but unaccounted for is either dying (the next attempt
    #: succeeds) or orphaned (the operator has to act). Both are reported immediately, by name.
    async def _assert_ports_free(self) -> None:
        """Refuse to launch while a port this instance needs is already taken on this machine.

        A conflict is otherwise silent or late: DCS fails to bind, or - being UDP - binds and loses
        the traffic, and the user sees a server that never comes up. Two bot clusters on one PC hand
        the same default ports to instances of both, so this has to be checked against the machine;
        the schema-level check only ever sees its own nodes.yaml.

        Each port is probed on the address its component binds: DCS uses every interface by default,
        while the WebGUI and the DCS-to-bot port are reached on ``dcs_host``. Probing the wrong one
        reports a free port for a bind that is about to fail.

        A port held while **this instance's own DCS process is still alive** is not a conflict and must
        not be reported as one: blaming "another DCS server or a second bot cluster" there is both wrong
        and alarming. Nor is it a reason to wait — a start request must not contain a shutdown wait. It
        is refused at once, and the message says which of the two situations it is: a status that is not
        down (the request is a duplicate start, and the port is ours by design) or a status that *is*
        down while a process of ours is alive (a crash that has not exited, or a DCS left behind by an
        earlier bot session).
        """
        instance = self.instance
        if not instance:
            return
        dcs_bind = self.settings.get('bind_address') or '0.0.0.0'
        local = instance.dcs_host
        ports = [
            ("DCS port", dcs_bind, instance.dcs_port.port, False),
            ("DCS port", dcs_bind, instance.dcs_port.port, True),
            ("WebGUI port", local, instance.webgui_port.port, False),
            ("bot port", local, instance.bot_port.port, True),
        ]

        def taken():
            for name, host, port, udp in ports:
                if not utils.is_port_free(host, port, udp=udp):
                    return name, host, port
            return None

        conflict = taken()
        own_process = await self.is_running() if conflict else False
        if conflict and own_process:
            # OUR process holds it, so this is not a port conflict and there is nothing to wait for. Two
            # readings, both reported immediately:
            #
            # * the instance is not down, so its own process is the holder BY DESIGN - the request is a
            #   duplicate start, and waiting for a running server to exit is wrong twice over;
            # * the instance IS down while a process of it is alive - the bot's state and reality disagree
            #   (a crash that has not exited, or a DCS left by an earlier bot session), and the operator
            #   needs to know that, not a 30-second stall followed by a message about a port.
            name, _host, port = conflict
            if self.status not in (Status.SHUTDOWN, Status.UNREGISTERED):
                hint = (" Use /server start to start it, or /server restart to replace it."
                        if self.status == Status.STOPPED else
                        " Use /server restart if you meant to replace it.")
                raise ServerAlreadyRunningError(
                    f"Server \"{instance.name}\" is already {self.status.value}: its own DCS process "
                    f"holds port {port}.{hint}"
                )
            raise ServerAlreadyRunningError(
                f"A DCS process of this instance is already running while the bot has the server as "
                f"'{self.status.value}' - left behind by an earlier launch or an earlier bot session. It "
                f"holds port {port}. Stop that process, or let it exit, and start the server again."
            )
        if conflict:
            name, host, port = conflict
            raise PortConflictError(
                f"{name} {port} is already in use on {host}. Another DCS server, or a second bot "
                f"cluster on this machine, is most likely holding it. Startup refused - give this "
                f"instance a different port in nodes.yaml."
            )

    @override
    async def start(self, *, preset: dict | list | str | None = None) -> bool:
        # A process start changes no mission, so a start that states no preset leaves the record alone.
        # A launch-driven start (the scheduler's stop-then-start shape) states the weather it already
        # applied, so the page names it — and states an empty set when it applied none, which clears.
        if preset is not None:
            await _record_launched_preset(self, preset, bool(preset))
        return await super().start()

    @override
    async def startup(self, modify_mission: bool | None = True, use_orig: bool | None = True, *,
                      preset: dict | list | str | None = None,
                      preset_name: str | list[str] | None = None,
                      announce: bool = False) -> None:
        # A duplicate start request is one where OUR OWN DCS PROCESS IS ALREADY ALIVE, never one where the
        # status merely reads as up: the scheduler's state loop marks a server LOADING and THEN schedules the
        # launch that starts it, so a bare ``status == LOADING`` test makes the scheduler skip its own launch
        # and leaves the server loading forever.
        if self.status in (Status.LOADING, Status.RUNNING, Status.PAUSED) and await self.is_running():
            # The process is up, so this is a duplicate - and that is neither an error nor rare: the boot
            # sequence, the state loop, a node coming back online and an operator's own /server startup can all
            # ask for the same server within seconds. Letting it through would put a second DCS on the same
            # port; reporting it as a failure fills the log with errors for a server that is fine.
            self.log.info(f"  => Server \"{self.name}\" is already {self.status.value} - ignoring this start "
                          f"request.")
            return
        await self._assert_resource_available()
        await self._assert_ports_free()
        if not utils.is_desanitized(self.node):
            if not self.node.locals['DCS'].get('desanitize', True):
                raise Exception("Your DCS installation is not desanitized properly to be used with DCSServerBot!")
            else:
                utils.desanitize(self)
        await asyncio.to_thread(self._cleanup_sqlite)
        self.status = Status.LOADING
        await self.init_extensions()
        await self.prepare_extensions()
        if modify_mission:
            await self.apply_mission_changes(use_orig=use_orig, preset=preset,
                                             preset_name=preset_name, announce=announce)
        else:
            # The extensions do not run here, so this start applies no preset itself. The record
            # follows the value the caller states: a launch that already applied the weather passes its
            # preset names, and a start that states none clears the record — the page would otherwise
            # name a preset this start never applied.
            await _record_launched_preset(self, preset, bool(preset), preset_name=preset_name)
        await asyncio.to_thread(self.do_startup)

        from services.firewall import FirewallService
        fw = ServiceRegistry.get(FirewallService)
        if fw:
            await fw.reset_fw_rules(self)

        timeout = 300 if self.node.locals.get('slow_system', False) else 180
        try:
            await self.wait_for_status_change([Status.SHUTDOWN, Status.STOPPED, Status.PAUSED, Status.RUNNING], timeout)
            if self.status == Status.SHUTDOWN:
                raise TimeoutError()
            if sys.platform == 'win32' and self.node.locals.get('DCS', {}).get('minimized', True):
                self._minimize()
        except (TimeoutError, asyncio.TimeoutError):
            # server crashed during launch?
            if self.status != Status.SHUTDOWN and not await self.is_running():
                self.status = Status.SHUTDOWN
            raise

    async def _startup_extensions(self) -> None:
        async with self._lock:
            startup_coroutines = [ext.startup() for ext in self.extensions.values()]
            results = await asyncio.gather(*startup_coroutines, return_exceptions=True)

            for res in results:
                if isinstance(res, Exception):
                    tb_str = "".join(
                        traceback.format_exception(type(res), res, res.__traceback__))
                    self.log.error("Error during startup_extension(): %s", tb_str)

    async def _shutdown_extensions(self) -> None:
        async with self._lock:
            running_extensions = [
                ext for ext in self.extensions.values() if await asyncio.to_thread(ext.is_running)
            ]
            shutdown_coroutines = [asyncio.to_thread(ext.shutdown) for ext in running_extensions]

            results = await asyncio.gather(*shutdown_coroutines, return_exceptions=True)

            for res in results:
                if isinstance(res, Exception):
                    self.log.error("Error during shutdown_extension()", exc_info=res)

    async def do_shutdown(self):
        self.status = Status.SHUTTING_DOWN
        slow_system = self.node.locals.get('slow_system', False)
        timeout = 300 if slow_system else 180
        await self.send_to_dcs({"command": "shutdown"})
        with suppress(TimeoutError, asyncio.TimeoutError):
            await self.wait_for_status_change([Status.STOPPED, Status.SHUTDOWN], timeout)
        self.current_mission = None

    @override
    async def shutdown(self, force: bool = False) -> None:
        if await self.is_running():
            if not force:
                await self.do_shutdown()
                # wait 30 / 60s for the process to terminate
                for i in range(1, 60 if self.node.locals.get('slow_system', False) else 30):
                    if not self.process or not self.process.is_running():
                        break
                    await asyncio.sleep(1)
            await self._terminate()
        self.status = Status.SHUTDOWN
        logfile = os.path.join(self.instance.home, 'Logs', 'dcs.log')
        if os.path.exists(logfile):
            shutil.copy2(logfile, os.path.join(self.instance.home, 'Logs',
                                               f"dcs-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.log"))

    @override
    async def is_running(self) -> bool:
        async with self._lock:
            if not self.process or not self.process.is_running():
                self.process = await asyncio.to_thread(
                    lambda: next(utils.find_process("DCS_server.exe|DCS.exe", self.instance.name), None)
                )
            return self.process is not None

    async def _mission_write_refused(self) -> bool:
        """Whether a mission-list write must be refused right now.

        The file belongs to DCS while its PROCESS is up: it holds ``net.missionlist`` in memory and
        rewrites ``serverSettings.lua`` itself on load and on its way out. ``Status.LOADING`` also
        covers the window in which a scheduler marks a server LOADING *before* it launches DCS, where
        the process is not up yet and the pointer must still be written — so the state alone is not
        the question, the process is.
        """
        if self.status not in MISSION_LIST_BUSY_STATES:
            return False
        return await self.is_running()

    async def _terminate(self) -> None:
        try:
            if not self.process or not self.process.is_running():
                return
            self.process.terminate()
            # wait 30 / 60s for the process to terminate
            for i in range(1, 60 if self.node.locals.get('slow_system', False) else 30):
                if not self.process or not self.process.is_running():
                    return
                await asyncio.sleep(1)
            else:
                self.process.kill()
        except psutil.NoSuchProcess:
            pass
        finally:
            self.process = None

    @override
    @performance_log()
    async def stop(self) -> None:
        async def wait_for_file_release(timeout: int):
            mission_file = self._get_current_mission_file()
            if not mission_file:
                return
            for i in range(0, timeout * 2):
                try:
                    with open(mission_file, mode='a'):
                        return
                except PermissionError:
                    await asyncio.sleep(0.5)
            else:
                raise TimeoutError()

        if self.status in [Status.PAUSED, Status.RUNNING]:
            timeout = 120 if self.node.locals.get('slow_system', False) else 60
            await self.send_to_dcs({"command": "stop_server"})
            await self.wait_for_status_change([Status.STOPPED], timeout)
            await wait_for_file_release(10)

    @override
    @performance_log()
    async def apply_mission_changes(self, filename: str | None = None, *, use_orig: bool | None = True,
                                    preset: dict | list | str | None = None,
                                    preset_name: str | list[str] | None = None,
                                    announce: bool = False) -> str | None:
        # The rewrite runs in the nested ``_rewrite`` and reports whether the per-load preset was
        # REALLY applied — a name the instance does not carry is ignored by the extension and rewrites
        # nothing. The record and the announcement follow THAT answer, never the request: a launch
        # nobody picked a preset for, or one that picked a name the instance does not carry, records
        # none and announces nothing.
        applied = False

        async def _rewrite() -> str | None:
            nonlocal applied
            mission = filename
            try:
                # disable autoscan
                if self.locals.get('autoscan', False):
                    self.disable_autoscan()
                if not mission:
                    mission = await self.get_current_mission_file()
                    if not mission:
                        self.log.warning("No mission found. Is your mission list empty?")
                        return None

                # select the mission file to use before creating a temp copy
                selected_filename = mission
                dirty = False
                for ext in self.extensions.values():
                    if type(ext).get_mission_file != Extension.get_mission_file:
                        new_selected_filename = await ext.get_mission_file(selected_filename)
                        if new_selected_filename != selected_filename:
                            self.log.info(f'  => {ext.name} selected {os.path.basename(new_selected_filename)}.')
                            selected_filename = new_selected_filename
                            dirty = True

                source_filename = utils.get_orig_file(selected_filename) if use_orig else selected_filename
                # A source that is gone cannot be rewritten: name it and carry on with the mission as
                # configured. Startup prunes a mission file that no longer exists from the list, so
                # failing the whole launch here would only hide a mission that CAN start.
                if not source_filename or not os.path.exists(source_filename):
                    self.log.warning(f"Mission file {selected_filename} not found - mission rewrite skipped.")
                    return mission
                temp_dir = tempfile.mkdtemp(prefix='dcssb-mission-')
                tmp_filename = os.path.join(temp_dir, os.path.basename(selected_filename))
                new_filename = tmp_filename

                try:
                    shutil.copy2(source_filename, tmp_filename)

                    # process all mission modifications on the temporary copy
                    dirty |= use_orig
                    for ext in self.extensions.values():
                        if type(ext).modify_mission != Extension.modify_mission:
                            # a None preset is passed as no keyword at all, so an extension still on the
                            # standalone ``modify_mission(self, filename)`` signature stays callable
                            try:
                                if preset is None:
                                    new_filename, _dirty = await ext.modify_mission(new_filename)
                                else:
                                    new_filename, _dirty = await ext.modify_mission(new_filename, preset=preset)
                            except Exception as ex:
                                # a failing extension (RealWeather without a METAR) is skipped: the others
                                # still apply, instead of loading the bare .orig without any of them
                                self.log.exception(ex)
                                continue
                            if _dirty:
                                self.log.info(f'  => {ext.name} applied on {os.path.basename(new_filename)}.')
                            dirty |= _dirty
                            # the per-load preset is REALLY applied only when the extension that
                            # CONSUMES it reports a change; a name it does not carry leaves the mission
                            # untouched, so nothing is recorded and nothing is announced. The consumer is
                            # named by its class, not imported: this module must not pull the extension
                            # in to answer the question.
                            if preset is not None and _dirty and type(ext).__name__ == "MizEdit":
                                applied = True

                    if not dirty:
                        return mission

                    writable_filename = utils.create_writable_mission(selected_filename)
                    shutil.copy2(new_filename, writable_filename)
                    return writable_filename

                except Exception as ex:
                    self.log.exception(ex)
                    if use_orig:
                        # never re-copy a source that may be the very thing that failed: check it
                        # first and fall back to the unmodified mission instead of raising again
                        orig_filename = utils.get_orig_file(selected_filename)
                        if orig_filename and os.path.exists(orig_filename):
                            writable_filename = utils.create_writable_mission(selected_filename)
                            shutil.copy2(orig_filename, writable_filename)
                            return writable_filename
                    return mission

                finally:
                    utils.safe_rmtree(temp_dir)
            finally:
                # enable autoscan
                if self.locals.get('autoscan', False):
                    self.enable_autoscan()

        result = await _rewrite()
        await _record_launched_preset(self, preset, applied, preset_name=preset_name)
        if applied and announce:
            await _announce_launched_preset(self, preset)
        return result

    async def keep_alive(self):
        if self.status in [Status.RUNNING, Status.PAUSED, Status.STOPPED]:
            await self.send_to_dcs({"command": "getMissionUpdate"})
        async with self.apool.connection() as conn:
            await conn.execute("""
                UPDATE instances SET last_seen = (now() AT TIME ZONE 'utc') 
                WHERE node = %s AND server_name = %s
            """, (self.node.name, self.name))

    @override
    async def uploadMission(
            self,
            filename: str,
            url: str,
            *,
            missions_dir: str | None = None,
            force: bool = False
    ) -> UploadStatus:
        if await self._mission_write_refused():
            # nothing is scanned, nothing is written and ``addMission`` is never reached: a file
            # landing now would be recorded in a settings write DCS overwrites itself.
            return UploadStatus.BUSY
        if not missions_dir:
            missions_dir = self.instance.missions_dir
        filename = os.path.normpath(os.path.join(missions_dir, filename))
        secondary = os.path.join(os.path.dirname(filename), '.dcssb', os.path.basename(filename))
        orig_filename = secondary + '.orig'

        for idx, name in enumerate(await self.getMissionList()):
            if (name == filename) or (name == secondary):
                if self.current_mission and idx == int(self.settings['listStartIndex']) - 1:
                    if not force:
                        return UploadStatus.FILE_IN_USE
                    else:
                        filename = utils.create_writable_mission(filename)
                break

        rc = await self.node.write_file(filename, url, force)
        if rc != UploadStatus.OK:
            return rc

        if (force or not self.locals.get('autoscan', False)) and self.locals.get('autoadd', True):
            await self.addMission(filename)
        # replace the original file with the new one
        if os.path.exists(orig_filename):
            shutil.copy2(filename, orig_filename)
        return UploadStatus.OK

    @override
    async def modifyMission(self, filename: str, preset: list | dict, use_orig: bool = True) -> str:
        from extensions.mizedit import MizEdit

        # create a writable mission
        new_filename = utils.create_writable_mission(filename)
        if use_orig:
            # get the orig file
            orig_filename = utils.get_orig_file(new_filename)
            # and copy the orig file over
            if orig_filename:
                shutil.copy2(orig_filename, new_filename)
        elif new_filename != filename:
            shutil.copy2(filename, new_filename)
        if preset:
            await MizEdit.apply_presets(self, new_filename, preset)
        return new_filename

    @override
    async def persist_settings(self):
        config_file = os.path.join(self.node.config_dir, 'servers.yaml')
        with open(config_file, mode='r', encoding='utf-8') as infile:
            config = new_yaml().load(infile)
        if self.name not in config:
            config[self.name] = {}
        config[self.name]['serverSettings'] = {
            "description": self.settings.get('description', ''),
            "advanced": self.settings.get('advanced', {}),
            "mode": self.settings.get('mode', '0'),
            "isPublic": self.settings.get('isPublic', True),
            "name": self.name,
            "password": self.settings.get('password', ''),
            "require_pure_textures": self.settings.get('require_pure_textures', True),
            "require_pure_scripts": self.settings.get('require_pure_scripts', True),
            "require_pure_clients": self.settings.get('require_pure_clients', True),
            "require_pure_models": self.settings.get('require_pure_models', True),
            "maxPlayers": self.settings.get('maxPlayers', 16)
        }
        with open(config_file, mode='w', encoding='utf-8') as outfile:
            new_yaml().dump(config, outfile)

    @override
    async def render_extensions(self, *, public: bool = False) -> list[dict]:
        ret: list[dict] = []
        for ext in self.extensions.values():
            with suppress(NotImplementedError):
                ret.append(await (ext.render_public() if public else ext.render()))
        return ret

    @override
    async def restart(self, modify_mission: bool | None = True, use_orig: bool | None = True, *,
                      preset: dict | list | str | None = None,
                      preset_name: str | list[str] | None = None,
                      announce: bool = False) -> None:
        current_mission = self._get_current_mission_file()
        if current_mission:
            # ``preset`` / ``preset_name`` / ``announce`` are forwarded so a restart with a weather
            # pick applies it — and records its name — by the SAME path a load does: a restart whose
            # caller states none keeps today's behaviour.
            await self.loadMission(current_mission, modify_mission=modify_mission, use_orig=use_orig,
                                   preset=preset, preset_name=preset_name, announce=announce)
        else:
            await self.stop()
            await self.start()

    @override
    async def getStartIndex(self) -> int:
        return self.settings.get('listStartIndex', 1)

    @override
    async def setStartIndex(self, mission_id: int) -> None:
        if mission_id > len(self.settings['missionList']):
            mission_id = 1
        if self.status in [Status.STOPPED, Status.PAUSED, Status.RUNNING]:
            await self.send_to_dcs({"command": "setStartIndex", "id": mission_id})
            # the process saves the file itself in these states, so only the cache is updated
            self.settings.set_cached('listStartIndex', mission_id)
        elif await self._mission_write_refused():
            # the pointer write below lands in DCS's own copy of ``serverSettings.lua`` while it loads
            raise RuntimeError(MISSION_LIST_BUSY_REFUSAL)
        else:
            # The pointer is written in every branch that is not refused: the DCS command moves
            # ``net.missionlist`` in the running process, but the bot's own cache — what ``getStartIndex``
            # and the mission list read — would otherwise keep the old index until a restart.
            self.settings['listStartIndex'] = mission_id

    @override
    async def setPassword(self, password: str | None):
        if self.status in [Status.STOPPED, Status.PAUSED, Status.RUNNING]:
            await self.send_to_dcs({"command": "setPassword", "password": password})
        else:
            self.settings['password'] = password or ''

    @override
    async def setCoalitionPassword(self, coalition: Coalition, password: str):
        if self.status in [Status.STOPPED, Status.PAUSED, Status.RUNNING]:
            if coalition == Coalition.BLUE:
                await self.send_to_dcs({"command": "setCoalitionPassword", "bluePassword": password or ''})
            elif coalition == Coalition.RED:
                await self.send_to_dcs({"command": "setCoalitionPassword", "redPassword": password or ''})
        else:
            advanced = self.settings['advanced']
            if coalition == Coalition.BLUE:
                if password:
                    advanced['bluePasswordHash'] = utils.hash_password(password)
                else:
                    advanced.pop('bluePasswordHash', None)
            else:
                if password:
                    advanced['redPasswordHash'] = utils.hash_password(password)
                else:
                    advanced.pop('redPasswordHash', None)
            self.settings['advanced'] = advanced

        async with self.apool.connection() as conn:
            await conn.execute('UPDATE servers SET {} = %s WHERE server_name = %s'.format(
                'blue_password' if coalition == Coalition.BLUE else 'red_password'),
                (password, self.name))

    @override
    async def addMission(self, path: str, *, idx: int = -1, autostart: bool = False) -> list[str]:
        path = os.path.normpath(path)
        # The WHOLE body is a mission-list write: the already-in-list branch moves the pointer and the
        # ``mission in missions`` branch delegates to ``replaceMission``, so the guard sits ahead of
        # both reads instead of inside the file branch only.
        if await self._mission_write_refused():
            raise RuntimeError(MISSION_LIST_BUSY_REFUSAL)
        # the OTHER spelling of this mission — its primary and its ``.dcssb`` copy are ONE mission. The
        # marker is a path COMPONENT (``logical_mission_path``), never a substring, so a directory whose
        # NAME merely contains ``.dcssb`` (``foo.dcssbbar``) is not mistaken for a copy.
        primary = utils.logical_mission_path(path)
        if primary != path:
            mission = primary
        else:
            mission = os.path.join(os.path.dirname(path), '.dcssb', os.path.basename(path))

        missions = await self.getMissionList()
        was_empty = not missions
        # we have this mission in the list already
        if path in missions or mission in missions:
            # if the replacement mission is in the list only, update it with the new mission
            if mission in missions:
                idx = missions.index(mission) + 1
                missions = await self.replaceMission(idx, path)
            else:
                idx = missions.index(path) + 1
            if autostart:
                if self.status in [Status.STOPPED, Status.PAUSED, Status.RUNNING]:
                    self.settings.set_cached('listStartIndex', idx)
                else:
                    self.settings['listStartIndex'] = idx
            return missions

        live = self.status in [Status.STOPPED, Status.PAUSED, Status.RUNNING]
        if live:
            data = await self.send_to_dcs_sync({
                "command": "addMission",
                "path": path,
                "index": idx,
                "autostart": autostart
            })
            self.settings.set_cached('missionList',
                                     [os.path.normpath(x) for x in data['missionList']])
        else:
            if idx > 0:
                missions.insert(idx - 1, path)
            else:
                missions.append(path)
            self.settings['missionList'] = missions
            if autostart:
                self.settings['listStartIndex'] = missions.index(path) + 1
        if was_empty and not autostart:
            # the FIRST mission in an empty rotation is the only one that can start, so it takes the
            # pointer whether or not the box was ticked. Any later mission must be ticked to become the
            # start one: adding never moves the pointer on its own.
            try:
                pointer = self.settings['missionList'].index(path) + 1
            except ValueError:
                pointer = 1
            if live:
                self.settings.set_cached('listStartIndex', pointer)
            else:
                self.settings['listStartIndex'] = pointer
        return self.settings['missionList']

    @override
    async def deleteMission(self, mission_id: int) -> list[str]:
        if self.status in [Status.PAUSED, Status.RUNNING] and self.mission_id == mission_id:
            raise AttributeError("Can't delete the running mission!")
        try:
            start = int(self.settings['listStartIndex'] or 1)
        except (KeyError, TypeError, ValueError):
            start = 1
        if self.status in [Status.STOPPED, Status.PAUSED, Status.RUNNING]:
            live = True
            data = await self.send_to_dcs_sync({"command": "deleteMission", "id": mission_id})
            self.settings.set_cached('missionList',
                                     [os.path.normpath(x) for x in data['missionList']])
        else:
            live = False
            if await self._mission_write_refused():
                raise RuntimeError(MISSION_LIST_BUSY_REFUSAL)
            missions = self.settings['missionList']
            missions.pop(mission_id - 1)
            self.settings['missionList'] = missions
        # THE POINTER MUST KEEP NAMING A MISSION. Every entry after the removed slot shifts down by one,
        # so a start index BEYOND that slot still names its own mission once decremented; the removed
        # slot itself is taken by the mission that followed it; a list that shrank under the pointer is
        # clamped to its new length, and an empty list has no start mission at all (0).
        count = len(self.settings['missionList'])
        if not count:
            new_start = 0
        else:
            new_start = start - 1 if mission_id < start else start
            new_start = max(1, min(new_start, count))
        if new_start != start:
            if live:
                dcs_index = data.get('listStartIndex')
                if dcs_index is not None and dcs_index == new_start:
                    # DCS already holds the computed pointer: cache it, send nothing
                    self.settings.set_cached('listStartIndex', new_start)
                    self.settings.set_cached('current', new_start)
                elif new_start:
                    # the process owns the index in those states: move it there too, so its own copy
                    # of the list does not put the old slot back
                    await self.setStartIndex(new_start)
                else:
                    self.settings.set_cached('listStartIndex', new_start)
            else:
                self.settings['listStartIndex'] = new_start
        return self.settings['missionList']

    @override
    async def setMissionList(self, missions: list[str]) -> list[str]:
        """Replace ``self.settings['missionList']`` with *missions* in ONE write.

        The ONE writer of the mission ORDER. It is **offline only**: while the DCS process is up
        (``LOADING`` / ``STOPPED`` / ``PAUSED`` / ``RUNNING`` with a process) it holds
        ``net.missionlist`` — the list AND the index — in memory and re-syncs the file from its own copy
        on every load and after every add/delete reply (``_load_mission_list`` / ``:1245`` / ``:1262``),
        so a file write made then is SILENTLY REVERTED. The file is authoritative only in
        ``{UNREGISTERED, SHUTDOWN}``; ``SHUTTING_DOWN`` with the process still up is refused too
        (:data:`MISSION_LIST_BUSY_STATES` via :meth:`_mission_write_refused`), because DCS writes
        ``serverSettings.lua`` itself on its way out and a write made then races that copy. A
        ``LOADING`` / ``SHUTTING_DOWN`` server whose process has already exited is writable.
        Anywhere else this REFUSES (the method is the last line, not the first — callers gate the
        control too).

        It validates before it writes, so nobody can put a wrong list in by calling it:

        * every entry must ALREADY be in the current list — a subset, so no invented path, no
          absolute path from a client and no traversal can enter the list this way;
        * no duplicates;
        * the currently loaded mission must survive — a list that drops it is refused with the ONE
          sentence the other surfaces use ("You can't delete the running mission."). The bot's own
          ``deleteMission`` guard compares a DB row id with a list index and never fires, so this
          check (by PATH, never by slot) is the working one.

        Then it recomputes the pointer BY PATH — ``listStartIndex`` must end up naming the same
        MISSION, not the same slot. ``_get_current_mission_file`` is the current path; the new list
        is searched for it (its ``.dcssb`` copy marker stripped, so a primary-spelled entry and the
        ``.dcssb`` file DCS reports as current are recognised as one mission), falling back to 1 (or
        0 for an empty list). Both ``listStartIndex`` and ``current`` are set.
        """
        if await self._mission_write_refused():
            raise RuntimeError(MISSION_LIST_BUSY_REFUSAL)
        if self.status in [Status.STOPPED, Status.PAUSED, Status.RUNNING]:
            raise RuntimeError("The mission list can only be changed while the server is not "
                               "running.")

        # ONE normaliser for every mission-path comparison (``core.utils.logical_mission_path``): a
        # path's ``.orig`` suffix and its ``.dcssb`` copy COMPONENT dropped, never a substring of a
        # longer directory name. A bare ``.replace('.dcssb', '')`` let a ``foo.dcssbbar`` directory
        # collide with its ``foobar`` twin, so a list that DROPS the running mission was accepted and
        # the pointer landed on the wrong mission.
        shorten = utils.logical_mission_path

        current = [os.path.normpath(x) for x in self.settings.get('missionList', [])]
        allowed = set(current) | {shorten(x) for x in current}
        norm_new = [os.path.normpath(x) for x in missions]
        for path in norm_new:
            if path not in allowed and shorten(path) not in allowed:
                raise ValueError(f"Mission '{path}' is not in the current mission list.")
        if len(set(norm_new)) != len(norm_new):
            raise ValueError("The mission list must not contain duplicates.")

        current_mission = self._get_current_mission_file()
        if current_mission is not None \
                and shorten(current_mission) not in {shorten(x) for x in norm_new}:
            raise AttributeError("You can't delete the running mission.")

        self.settings['missionList'] = norm_new
        if not norm_new:
            idx = 0
        elif current_mission is None:
            idx = 1
        else:
            target = os.path.normpath(current_mission)
            if target in norm_new:
                idx = norm_new.index(target) + 1
            else:
                logical = shorten(current_mission)
                idx = next((position for position, entry in enumerate(norm_new, start=1)
                            if shorten(entry) == logical), 1)
        self.settings['listStartIndex'] = self.settings['current'] = idx
        return self.settings['missionList']

    @override
    async def replaceMission(self, mission_id: int, path: str) -> list[str]:
        path = os.path.normpath(path)
        if self.status in [Status.STOPPED, Status.PAUSED, Status.RUNNING]:
            data = await self.send_to_dcs_sync({
                "command": "replaceMission",
                "index": mission_id,
                "path": path
            })
            if data:
                if data.get('missionList') is not None:
                    self.settings.set_cached('missionList',
                                             [os.path.normpath(x) for x in data['missionList']])
                if data.get('listStartIndex') is not None:
                    self.settings.set_cached('listStartIndex', data['listStartIndex'])
        else:
            if await self._mission_write_refused():
                raise RuntimeError(MISSION_LIST_BUSY_REFUSAL)
            previous = self.settings['missionList']
            missions = previous.copy()
            missions[mission_id - 1] = path
            try:
                self.settings['missionList'] = missions
            except OSError:
                # SettingsDict updates its cache before writing serverSettings.lua.
                self.settings.set_cached('missionList', previous)
                raise
        return self.settings['missionList']

    @override
    async def loadMission(self, mission: int | str, modify_mission: bool | None = True,
                          use_orig: bool | None = True, no_reload: bool | None = False, *,
                          preset: dict | list | str | None = None,
                          preset_name: str | list[str] | None = None,
                          announce: bool = False) -> bool | None:

        mission_list = await self.getMissionList()
        start_index = int(self.settings.get('listStartIndex', 1))
        try:
            current_mission = self._get_current_mission_file()
            current_index = mission_list.index(current_mission) + 1
        except ValueError:
            current_index = start_index if start_index < len(mission_list) else 1
            current_mission = mission_list[current_index - 1]

        if isinstance(mission, int):
            mission = mission_list[mission - 1]

        # we should not reload the running mission
        if no_reload and mission == current_mission:
            self.log.debug("Skipping loadMission(current_mission) as no_reload is True.")
            return None

        if modify_mission:
            filename = await self.apply_mission_changes(mission, use_orig=use_orig, preset=preset,
                                                        preset_name=preset_name,
                                                        announce=announce)
        else:
            # The extensions do not run here, so this load applies no preset itself. The record follows
            # the value the caller states: a launch that already applied the weather passes its preset
            # names (or the document AND the name it came from), and a load that states none clears the
            # record.
            await _record_launched_preset(self, preset, bool(preset), preset_name)
            if use_orig:
                filename = utils.create_writable_mission(mission)
                orig_mission = utils.get_orig_file(mission)
                shutil.copy2(orig_mission, filename)
            else:
                filename = mission

        if filename is not None and filename != mission:
            # An extension can already have switched this slot during apply_mission_changes.
            if mission == current_mission or mission in mission_list:
                index = current_index if mission == current_mission else mission_list.index(mission) + 1
                mission_list = await self.getMissionList()
                if index <= len(mission_list) and os.path.normpath(mission_list[index - 1]) != os.path.normpath(filename):
                    mission_list = await self.replaceMission(index, filename)

        if self.status == Status.STOPPED:
            try:
                idx = mission_list.index(filename) + 1
                self.settings['listStartIndex'] = self.settings['current'] = idx
                return await self.start()
            except ValueError:
                return False
        else:
            timeout = 300 if self.node.locals.get('slow_system', False) else 180
            try:
                idx = mission_list.index(filename) + 1
                if idx == current_index:
                    self.log.debug(f"loadMission(): {idx} == current_index, startMission({filename})")
                    rc = await self.send_to_dcs_sync({
                        "command": "startMission",
                        "filename": filename
                    }, timeout=timeout)
                else:
                    self.log.debug(f"loadMission(): startMission({idx})")
                    rc = await self.send_to_dcs_sync({
                        "command": "startMission",
                        "id": idx
                    }, timeout=timeout)
            except ValueError:
                self.log.debug(f"loadMission(): Can't find index, startMission({filename})")
                rc = await self.send_to_dcs_sync({
                    "command": "startMission",
                    "filename": filename
                }, timeout=timeout)

            # We could not load the mission
            result = rc['result'] if isinstance(rc['result'], bool) else (rc['result'] == 0)
            if not result:
                return False
            # wait for a status change (STOPPED or LOADING)
            await self.wait_for_status_change([Status.STOPPED, Status.LOADING], timeout=120)
            # wait until we are running again
            await self.wait_for_status_change([Status.RUNNING, Status.PAUSED], timeout=300)
        return True

    @override
    async def loadNextMission(self, modify_mission: bool | None = True, use_orig: bool | None = False) -> bool:
        init_mission_id = int(self.settings['listStartIndex'])
        max_mission_id = len(self.settings['missionList'])
        mission_id = init_mission_id + 1
        if mission_id > max_mission_id:
            mission_id = 1
        while not await self.loadMission(mission_id, modify_mission, use_orig):
            mission_id += 1
            if mission_id > max_mission_id:
                mission_id = 1
            if mission_id == init_mission_id:
                break
        else:
            return True
        return False

    @override
    async def getMissionList(self) -> list[str]:
        return [os.path.normpath(x) for x in self.settings.get('missionList', [])]

    @cache_with_expiration(60)
    async def _find_extensions(self, only_installable: bool = False) -> Iterable[str]:
        from core import Extension, InstallableExtension

        extensions: set[str] = set()
        root_pkg = importlib.import_module('extensions')

        for finder, module_name, is_pkg in pkgutil.walk_packages(
                path=root_pkg.__path__, prefix=root_pkg.__name__ + "."
        ):
            # We're only interested in modules named 'extension.py'
            if not module_name.endswith(".extension"):
                continue

            try:
                mod = importlib.import_module(module_name)
                for name, obj in inspect.getmembers(mod, inspect.isclass):
                    if obj is Extension or obj is InstallableExtension:
                        continue
                    if not only_installable and issubclass(obj, Extension):
                        extensions.add(name)
                    elif only_installable and issubclass(obj, InstallableExtension):
                        extensions.add(name)
            except Exception:
                pass

        return extensions

    @override
    async def list_extensions(self, *, only_installable: bool = False, active: bool | None = None) -> list[str]:
        ext = await self._find_extensions(only_installable=only_installable)
        if active is not None:
            if not self.extensions:
                await self.init_extensions()
            if only_installable:
                subclass = InstallableExtension
            else:
                subclass = Extension
            if active:
                ext = [
                    x.__class__.__name__
                    for x in self.extensions.values()
                    if issubclass(type(x), subclass) and x.enabled
                ]
            else:
                ext = [x for x in ext if x not in self.extensions]
        return sorted(ext)

    @override
    async def run_on_extension(self, extension: str, method: str, **kwargs) -> Any:
        ext = self.extensions.get(extension)
        if not ext:
            if method == "is_installed":
                ext = self.load_extension(extension)
                self.extensions[extension] = ext
            else:
                raise ValueError(f"Extension {extension} not found.")
        # Check if the command exists in the extension object
        if not hasattr(ext, method):
            raise ValueError(f"Command {method} not found in extension {extension}.")

        # Access the method
        _method = getattr(ext, method)

        # Check if it is a coroutine
        if inspect.iscoroutinefunction(_method):
            result = await _method(**kwargs)
        else:
            result = await asyncio.to_thread(_method, **kwargs)
        return result

    @override
    async def config_extension(self, name: str, config: dict | None = None) -> dict:
        config_file = os.path.join(self.node.config_dir, 'nodes.yaml')
        data: dict = new_yaml().load(Path(config_file).read_text(encoding='utf-8'))
        all_config = data.get(self.node.name, {})
        node_config = all_config.setdefault('extensions', {})
        extensions = all_config.setdefault('instances', {}).setdefault(
            self.instance.name, {}).setdefault('extensions', {})
        if not config:
            return {
                "Node": node_config.get(name, {}),
                "Instance": extensions.get(name, {})
            }

        if 'Node' in config:
            node_config[name] = node_config.get(name, {}) | config.get('Node', {})
        if 'Instance' in config:
            extensions[name] = extensions.get(name, {}) | config.get('Instance', {})
        with open(config_file, 'w', encoding='utf-8') as f:
            new_yaml().dump(data, f)
        # re-read config
        self.node.locals = self.node.read_locals()
        self.locals |= self.node.locals['instances'][self.instance.name]
        self.instance.locals |= self.node.locals['instances'][self.instance.name]
        if name in self.extensions:
            self.extensions[name].config = self.node.locals.get('extensions', {}).get(name, {}) | self.locals['extensions'][name]
            return self.extensions[name].config
        else:
            return extensions[name]

    @override
    async def enable_extension(self, name: str, config: dict | None = None) -> bool:
        ext = self.extensions.get(name)
        old_config = None
        if not ext:
            ext = self.load_extension(name, config)
            self.extensions[name] = ext
        elif config:
            # a loaded extension is enabled with the config it was given (e.g. a key from /extension enable)
            old_config = ext.config
            ext.config = ext.config | config.get('Node', {}) | config.get('Instance', {})
        enabled = False
        try:
            enabled = bool(ext) and await ext.enable()
        finally:
            if not enabled and old_config is not None:
                ext.config = old_config
        if enabled:
            await self.config_extension(name, utils.deep_merge(config or {}, {"Instance": {"enabled": True}}))
        return enabled

    @override
    async def disable_extension(self, name: str) -> bool:
        key = name
        ext = self.extensions.get(name)
        if ext is None:
            # NOT LOADED IS NOT A FAILURE, provided the name is one this server KNOWS. An extension
            # can be configured and still not be loaded — it was skipped at start-up, or it failed to
            # load — while its block still says ``enabled: true``. A name NO block carries is a
            # different thing (a typo would write a block for an extension that does not exist), so
            # that stays a refusal.
            configured = self._configured_extension_name(name)
            if configured is None:
                raise InstallException(f"Extension '{name}' not found")
            # AND IT IS STILL A SWITCH-OFF TO CARRY OUT: the extension's OWN ``disable()`` is what
            # runs its shutdown hook and removes a package it installed (Olympus uninstalls its mod
            # there), so it is built from the configuration and asked — flag-only would leave the
            # package behind while the configuration claims the extension is off. Only a name whose
            # CLASS is gone has nothing left to run.
            key = configured
            try:
                ext = self.load_extension(configured)
            except InstallException:
                ext = None
            except Exception:
                # THE CLASS IS THERE BUT CANNOT BE BUILT (an unusable configuration, a missing
                # dependency): its own disable() cannot run, so nothing can be uninstalled — but the
                # operator still asked for OFF, and the runtime keeps nothing alive. Say in the log
                # that the package was left alone; never answer "not found" and leave the switch ON.
                self.log.exception(f"Extension {configured} could not be built to disable it")
                ext = None
            if ext is None:
                await self.config_extension(key, {"Instance": {"enabled": False}})
                return True
        if await ext.disable():
            await self.config_extension(key, {"Instance": {"enabled": False}})
            self.extensions.pop(key, None)
            return True
        return False

    def _configured_extension_name(self, name: str) -> str | None:
        """The name this server's configuration holds for *name*, in its own spelling — else ``None``.

        The blocks are the register of names this server knows about: the instance's own block first,
        then the node's (the per-node default an instance inherits), then the extensions that run with
        no block at all. The comparison is case-insensitive — a caller may spell a name differently,
        and a block differing only by case would be a second configuration of one extension — but the
        spelling returned is the CONFIGURED one, because that is the key a write must land on.
        """
        wanted = str(name or "").lower()
        for blocks in (self.locals.get('extensions', {}), self.node.locals.get('extensions', {})):
            for configured in blocks or {}:
                if str(configured).lower() == wanted:
                    return str(configured)
        for default in DEFAULT_EXTENSIONS:
            if str(default).lower() == wanted:
                return str(default)
        return None

    @override
    async def cleanup(self) -> None:
        tempdir = os.path.join(tempfile.gettempdir(), self.instance.name)
        await asyncio.to_thread(utils.safe_rmtree, tempdir)

    @override
    async def getAllMissionFiles(self) -> list[tuple[str, str]]:
        result = []
        # A PERSISTENT MISSION IS A ``.sav`` FILE: ``/mission persistence`` renames it and points
        # ``missionList`` at it, so both kinds are missions here — the same pair every other listing
        # in the bot asks for. Listing only ``*.miz`` left a configured ``.sav`` unresolved, which the
        # tab read as ``missing`` and the download refused as "not found".
        base_dir, all_missions = await self.node.list_directory(self.instance.missions_dir,
                                                                pattern=["*.miz", "*.sav"],
                                                                ignore=['.dcssb', 'Scripts', 'Saves'], traverse=True)
        for mission in all_missions:
            orig = utils.get_orig_file(mission, create_file=False)
            secondary = os.path.join(
                os.path.dirname(mission), '.dcssb', os.path.basename(mission)
            )
            if orig and os.path.getmtime(orig) > os.path.getmtime(mission):
                file = orig
            else:
                file = mission
            if os.path.exists(secondary) and os.path.getmtime(secondary) > os.path.getmtime(file):
                file = secondary

            # the LOGICAL name of the winning copy, by the ONE shared normaliser (``.orig`` suffix and
            # ``.dcssb`` COMPONENT dropped — never a substring, so ``foo.dcssbbar``/``foobar`` never
            # collide). A local copy here is exactly the drift this replaces.
            result.append((utils.logical_mission_path(file), file))

        return result

    def _install_plugin(self, plugin: str) -> None:
        source_path = f'./plugins/{plugin}/lua'
        if os.path.exists(source_path):
            target_path = os.path.join(self.instance.home, 'Scripts', 'net', 'DCSServerBot', plugin)
            shutil.copytree(source_path, target_path, dirs_exist_ok=True)
            self.log.debug(f'    => Plugin {plugin.capitalize()} installed.')

    @override
    async def install_plugin(self, plugin: str) -> None:
        self._install_plugin(plugin)

    @override
    async def uninstall_plugin(self, plugin: str) -> None:
        target_path = os.path.join(self.instance.home, 'Scripts', 'net', 'DCSServerBot', plugin)
        if os.path.exists(target_path):
            utils.safe_rmtree(target_path)
            self.log.debug(f'    => Plugin {plugin.capitalize()} uninstalled.')

    @override
    async def get_config(self) -> dict:
        return self.read_locals()


async def _record_launched_preset(server, preset: dict | list | str | None, applied: bool,
                                  preset_name: str | list[str] | None = None) -> None:
    """Write what this load was launched with to the server's ``servers`` row.

    The row is the ONE home of the fact: ``launched_preset`` is the preset NAME and
    ``launched_preset_temporary`` marks a preset built on the spot (which has no name). A load that
    applied nothing — no preset asked for, or a NAME the server does not carry — CLEARS both, so the
    record always describes the mission that is running now and never the previous one. The fact
    belongs to the NAMED server (``servers`` is keyed by ``server_name`` alone), NOT to the instance
    slot, which can be rebound from one server to the next; the row itself is created by the node when
    the server registers (``ServerImpl.__init__``). A server with no pool (a test double, an early boot)
    records nothing rather than raising.

    ``preset_name`` names a preset whose VALUE is a DOCUMENT — a preset read out of a preset file,
    which carries the change itself and no name in it. When it is stated and the preset was really
    applied, the record takes that name and is not temporary. A LIST states every name the launch
    applied and is joined in the launch's own order, each name VERBATIM (a preset name is operator
    data looked up exactly, so a name whose file spells `` Snow `` is recorded as `` Snow ``).
    ``None`` (every other caller) derives the record from ``preset`` alone, exactly as before.
    """
    pool = getattr(server, "apool", None)
    server_name = getattr(server, "name", None)
    if pool is None or not server_name:
        return
    name: str | None = None
    temporary = False
    if applied:
        if preset_name is not None:
            if isinstance(preset_name, (list, tuple)):
                name = ", ".join(str(entry) for entry in preset_name if entry is not None) or None
            else:
                name = preset_name
        elif isinstance(preset, str):
            name = preset
        elif isinstance(preset, list):
            names = [entry for entry in preset if isinstance(entry, str)]
            name = ", ".join(names) if names else None
            temporary = not names
        else:
            temporary = True
    async with pool.connection() as conn:
        await conn.execute("""
            UPDATE servers SET launched_preset = %s, launched_preset_temporary = %s
            WHERE server_name = %s
        """, (name, temporary, server_name))


async def _announce_launched_preset(server, preset: dict | list | str | None) -> None:
    """Tell the players on the server that its weather was changed for this mission.

    Only the NODE can honestly announce: only it knows a preset was really applied, so a launch that
    asked for a name the instance does not carry never reaches here. The message is the node's own
    English sentence — it is delivered to DCS, not to a localised console — and a failed announcement
    is logged, never raised: the mission must load whether or not the popup could be delivered.
    """
    if isinstance(preset, str) and preset:
        message = f"New weather is in effect for this mission (preset '{preset}')."
    else:
        message = "New weather is in effect for this mission."
    try:
        await server.sendPopupMessage(Coalition.ALL, message)
    except Exception:
        server.log.exception("Could not announce the weather change on server \"%s\".", server.name)
