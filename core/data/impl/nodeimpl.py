import aiofiles
import aiohttp
import asyncio
import atexit
import certifi
import discord
import glob
import gzip
import json
import logging
import math
import os
import platform
import psutil
import psycopg
import psycopg_pool
import re
import shutil
import sqlparse
import ssl
import subprocess
import sys
import zlib

if sys.platform == 'win32':
    from core.process.win32.cpu import get_cpu_name
else:
    from core.process.linux.cpu import get_cpu_name

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from core import utils, Status, Port, PortType
from core.const import (SAVED_GAMES, DEFAULT_POOL_MAX, POOL_SIZE_FLOOR, derived_pool_max_sync)
from core.data.maintenance import ServerMaintenanceManager
from core.data.resources import ResourceRegistry, scope_of
from core.data.node import UPDATE_SERVERS_UP, UPDATE_STOOD_BY
from core.data.resource_window import ResourceWindowProtocol, ResourceWindows, WINDOW_WAIT
from core.translations import get_translation
from core.utils.db_setup import rebuild_url
from datetime import datetime
from discord.ext import tasks
from gzip import BadGzipFile
from migrate import migrate
from packaging.version import parse
from pathlib import Path
from psycopg import sql
from psycopg.errors import ConnectionTimeout, UniqueViolation, UndefinedTable, UndefinedColumn
from psycopg.types.json import Json
from psycopg_pool import ConnectionPool, AsyncConnectionPool
from typing import Awaitable, Callable, Any, Literal, NamedTuple, cast
from typing_extensions import override
from urllib.parse import urlparse, quote, unquote
from version import __version__
from zoneinfo import ZoneInfo

from core.autoexec import Autoexec
from core.data.dataobject import DataObjectFactory
from core.data.node import Node, UploadStatus, SortOrder, FatalException, InstallationException
from core.data.instance import Instance
from core.data.impl.instanceimpl import InstanceImpl
from core.data.server import Server
from core.data.impl.serverimpl import ServerImpl
from core.services.registry import ServiceRegistry
from core.utils import configwrite
from core.utils.configwrite import ConfigWriteError
from core.utils.helper import YAMLError, cache_with_expiration
from core.utils.os import disk_root, drive_label, get_drive_space, read_version_marker

from core.utils.yaml_helper import new_yaml
from ruamel.yaml.error import MarkedYAMLError


__all__ = [
    "NodeImpl",
    "DEFAULT_PLUGINS",
    "cluster_pool_sizes",
]


def _write_mode(overwrite: bool) -> Literal["wb", "xb"]:
    """The ``open`` mode of one write: ``'xb'`` (create, never replace) unless *overwrite*."""
    return "wb" if overwrite else "xb"


def _discard_own_file(path: str, log: Any) -> None:
    """Remove a file THIS call created exclusively and then failed to fill.

    Only the create-owner may call it: a name that answered ``FileExistsError`` belongs to another
    writer and is never removed. A removal that itself fails is logged, never raised — the caller is
    already returning ``WRITE_ERROR`` for the original failure.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as ex:
        log.error("Could not remove the partial file %s: %s", path, ex)


REPO_URL = "https://api.github.com/repos/Special-K-s-Flightsim-Bots/DCSServerBot/releases"
#: The branch an installation that came from an ARCHIVE follows - the same one ``update.py``
#: installs. A checkout follows the branch it sits on instead, and asks git about it.
MAIN_BRANCH = 'master'
BRANCH_URL = "https://api.github.com/repos/Special-K-s-Flightsim-Bots/DCSServerBot/branches/{}"
#: The main branch's own ``version.py``, read raw: it is the version such an installation would move
#: to, and a release tag cannot answer that (the branch moves without one).
BRANCH_VERSION_URL = f"https://raw.githubusercontent.com/Special-K-s-Flightsim-Bots/DCSServerBot/{MAIN_BRANCH}/version.py"

#: How long GitHub gets to answer an update check on a RUNNING node. A check that hangs must not
#: stall a boot, a console poll or a lifecycle command.
GITHUB_CHECK_TIMEOUT = 15.0
LOGIN_URL = 'https://api.digitalcombatsimulator.com/gameapi/login/'
LOGOUT_URL = 'https://api.digitalcombatsimulator.com/gameapi/logout/'
UPDATER_URL = 'https://api.digitalcombatsimulator.com/gameapi/updater/branch/{}/'
LICENSES_URL = 'https://www.digitalcombatsimulator.com/checklicenses.php'

log = logging.getLogger(__name__)

RESTART = -1
SHUTDOWN = -2
UPDATE = -3

#: THE NODE READ PATH'S OWN CEILING. ``read_file_window`` moves a BOUNDED window and nothing
#: else; this is the hard upper bound on ``length`` — the most bytes ONE window read will ever move,
#: whatever a caller asks. It lives on the PRIMITIVE, not on the one caller (the console passes 64
#: KiB), so a future caller cannot turn the windowed read back into a whole-file transfer: a length
#: above this is CLAMPED to it. 1 MiB is 16x the console's window — room for a larger viewer — and
#: still small enough that the read can never pull a multi-megabyte log into one response.
NODE_READ_WINDOW_MAX_BYTES = 1024 * 1024

#: The mount options that mark a drive as NOT room a node's own files live on: a removable medium
#: (a USB stick), a CD-ROM and a remote share. ``NodeImpl.disk_usage`` leaves every one of them out.
UNUSABLE_MOUNT_FLAGS: tuple[str, ...] = ("removable", "cdrom", "remote")


def _filesystem_id(mountpoint: str):
    """An opaque id for the FILESYSTEM behind *mountpoint* — ``st_dev``, or the mount point itself.

    A volume mounted at two paths (a bind mount, WSL's own ``/mnt/wslg/distro``) is ONE drive and
    must be ONE line, so the id is the device the mount resolves to rather than the path. A mount
    that cannot be ``stat``-ed is its own id: two unreadable mounts are never merged into one.
    """
    try:
        return os.stat(mountpoint).st_dev
    except (OSError, ValueError):
        return mountpoint


#: HOW LONG ``NodeImpl.__aexit__`` waits for an in-flight DCS update before the database pools close under it. The
#: installer runs in a thread and cannot be stopped, so the update task keeps stepping servers down and restoring
#: them long after the shutdown flag is set; closing the pools first makes that cleanup fail on a closed pool. The
#: wait is bounded: a shutdown must still finish when the update cannot.
DCS_UPDATE_SHUTDOWN_WAIT = 30.0


def update_done_event(node) -> asyncio.Event:
    """This node's in-flight record for a DCS update: CLEARED while one runs, SET when none does.

    Created SET, so a node that never updated reads idle. Created on first use rather than in ``__init__`` alone,
    because ``dcs_update`` and ``__aexit__`` are also driven against light doubles that carry no such field.
    """
    event = getattr(node, 'dcs_update_done', None)
    if event is None:
        event = asyncio.Event()
        event.set()
        node.dcs_update_done = event
    return event


def file_identity(st: os.stat_result) -> int | float:
    """A file's IDENTITY: a value that does NOT change when the file is APPENDED to but DOES change
    when it is REPLACED — the signal a follower needs to tell a growing log from a ROTATED one.

    ``st_ctime`` is the natural choice ON WINDOWS, where it IS the creation time. On POSIX it is the
    inode-change time, which the kernel updates on EVERY WRITE — using it there would reset the view
    on every appended line, so on POSIX this reports the file's INODE (``st_ino``) instead: stable
    across an append, and different for a replacement file written by a rotation. ``st_birthtime``
    (the true creation time, on macOS/BSD) is preferred where the platform provides it.
    """
    created = getattr(st, "st_birthtime", None)
    if created:
        return created
    if os.name == "nt":
        return st.st_ctime
    return st.st_ino

# Internationalisation
_ = get_translation('core')

# Default Plugins
DEFAULT_PLUGINS = [
    "mission",
    "scheduler",
    "help",
    "admin",
    "userstats",
    "missionstats",
    "monitoring",
    "gamemaster",
    "creditsystem",
    "cloud"
]

_sync_pools: list[ConnectionPool] = []


def _close_sync_pools() -> None:
    """Close a still-open sync pool while joining its worker threads is still legal.

    ``ConnectionPool.__del__`` joins its workers, which raises ``PythonFinalizationError`` once the
    interpreter is finalizing. ``close_db()`` covers a normal shutdown; this covers a shutdown
    interrupted before it. ``close()`` is idempotent, so after a clean shutdown this does nothing.
    """
    for pool in _sync_pools:
        if not pool.closed:
            try:
                pool.close()
            except Exception:
                pass


atexit.register(_close_sync_pools)


class _GitState(NamedTuple):
    """What a checkout's git state says, read WITHOUT asking which branch it is on.

    Every field survives a DETACHED HEAD — the state a release tag gives — where ``repo.active_branch``
    raises and ``origin.refs[<name>]`` has nothing to find, because ``origin.refs`` holds REMOTE
    BRANCHES ONLY and a tag never appears there. ``detached`` is what callers branch on; ``pinned``
    names the tag HEAD sits exactly on, which is how a pinned installation describes itself.

    ``target`` is the commit an update would move to: the tracking branch's commit for a normal
    checkout, the default branch's otherwise, and ``None`` when nothing could be resolved — never
    guessed.
    """

    detached: bool
    current: str
    pinned: str | None
    branch: str | None
    tracking: str | None
    default_branch: str | None
    target: str | None


def _default_branch(repo: Any) -> str | None:
    """The repository's own default branch, from ``refs/remotes/origin/HEAD``, or ``None``."""
    try:
        return repo.git.symbolic_ref('refs/remotes/origin/HEAD').split('/')[-1]
    except Exception:
        return None

def _tracking_of(branch: Any) -> Any:
    """*branch*'s tracking reference, or ``None`` — a branch with no upstream is not an error."""
    try:
        return branch.tracking_branch()
    except Exception:
        return None

def _read_git_state(repo: Any) -> _GitState:
    """Read *repo*'s state in a way that cannot raise on a detached HEAD; git's own errors still raise."""
    current = repo.head.commit.hexsha
    default_branch = _default_branch(repo)
    if repo.head.is_detached:
        try:
            pinned = repo.git.describe('--tags', '--exact-match')
        except Exception:
            pinned = None       # detached, but between tags: not a pinned RELEASE
        return _GitState(True, current, pinned, None, None, default_branch, None)
    branch = repo.active_branch.name
    tracking = _tracking_of(repo.active_branch)
    if tracking is not None:
        target = tracking.commit.hexsha
    else:
        names = [f'origin/{branch}'] + ([f'origin/{default_branch}'] if default_branch else [])
        by_name = {ref.name: ref.commit.hexsha for ref in repo.remotes.origin.refs}
        target = next((by_name[n] for n in names if n in by_name), None)
    return _GitState(False, current, None, branch,
                     tracking.name if tracking is not None else None, default_branch, target)

def _unpin_argv(repo: Any, state: _GitState) -> list[str] | None:
    """The ``git`` arguments that leave a detached HEAD for the default branch, or ``None``.

    A clone made WITH ``--branch <tag>`` has no local branch at all, so getting back onto the update
    stream means creating one that tracks origin's default; a clone that kept its branch only needs a
    checkout. Both forms were exercised against real tagged clones (one of each shape) before this was
    written; the caller runs these arguments through git itself.
    """
    if not state.detached or not state.default_branch:
        return None
    default = state.default_branch
    if default in [branch.name for branch in repo.branches]:
        return ['checkout', default]
    return ['checkout', '-b', default, '--track', f'origin/{default}']


def _dependent_names(instances) -> list[str]:
    """The names this node's servers have to another cluster: ``instance.server_name``, never the instance key.

    The rows are read by consumers that compare ``server.name`` — which comes from ``Config/serverSettings.lua``
    and differs from the ``instances:`` key (the Saved Games folder) in any normal install. A row keyed by the
    folder name matches no server, so a follower would publish 0 while its DCS runs.

    ``None`` and the ``n/a`` placeholder name no server, so neither is registered.
    """
    names = set()
    for instance in instances:
        name = getattr(instance, 'server_name', None)
        if name and name != 'n/a':
            names.add(name)
    return sorted(names)


def update_target(branch: str | None, version: str | None) -> str:
    """How an update's audit rows name what is being updated TO.

    Built from whichever halves the caller supplied: the autoupdate timer and a cron action name the branch only, a
    website action and ``/dcs update`` name both, and a caller that names neither still gets a readable phrase.
    """
    if version and branch:
        return f"version {version}@{branch}"
    if version:
        return f"version {version}"
    if branch:
        return f"branch {branch}"
    return "the newest version"


async def send_audit(node, message: str, *, actor: str | None = None) -> None:
    """Write ONE audit row through the bot service, and never raise.

    The bot service runs on the master only, so a row written on any other node travels as the same RPC the update's
    end row has always used. Auditing reports on work that is already under way: a failed write is logged to the module
    logger and the caller continues — an audit must never be able to abort the update, the step-down or the restore it
    reports on.

    :param actor: the Discord user's display name when a person triggered the work, otherwise ``None``. It travels in
        the entry's own ``actor`` column, never inside the message.
    """
    from services.bot import BotService
    from services.servicebus import ServiceBus

    params: dict[str, Any] = {"message": message}
    if actor:
        params["actor"] = actor
    try:
        bus = ServiceRegistry.get(ServiceBus)
        if bus is None:
            raise RuntimeError("no bot service is running in this process")
        await bus.send_to_node({
            "command": "rpc",
            "service": BotService.__name__,
            "method": "audit",
            "params": params
        })
    except Exception as ex:
        log.warning(f"- Could not write the audit entry '{message}': {ex}")


#: The database pool's connection-acquisition wait, in seconds, when the node's locals say nothing.
#: Above psycopg's ``connect_timeout`` (10 s) and below the ServiceBus watchdog (60 s): a stalled
#: database has to time out as a pool wait and be reported as one, not as a hung event listener.
POOL_TIMEOUT_DEFAULT = 20.0
#: The wait a node marked ``slow_system`` never goes below.
POOL_TIMEOUT_SLOW = 30.0
#: The accepted range for a configured ``pool_timeout``: above ``connect_timeout``, and the ceiling
#: stays under the 60 s watchdog.
POOL_TIMEOUT_MIN = 15.0
POOL_TIMEOUT_MAX = 45.0


def pool_timeout(locals_: dict | None) -> float:
    """The pool's acquisition wait for a node's *locals*, in seconds.

    ``pool_timeout`` sets it. :data:`POOL_TIMEOUT_DEFAULT` stands in for an absent or non-numeric
    value, the result is clamped to :data:`POOL_TIMEOUT_MIN` .. :data:`POOL_TIMEOUT_MAX`, and a
    ``slow_system`` node is lifted to at least :data:`POOL_TIMEOUT_SLOW`.
    """
    locals_ = locals_ or {}
    try:
        timeout = float(locals_.get('pool_timeout', POOL_TIMEOUT_DEFAULT))
    except (TypeError, ValueError):
        timeout = POOL_TIMEOUT_DEFAULT
    timeout = min(max(timeout, POOL_TIMEOUT_MIN), POOL_TIMEOUT_MAX)
    if locals_.get('slow_system', False):
        timeout = max(timeout, POOL_TIMEOUT_SLOW)
    return timeout


#: The per-statement row-lock wait for a node's pools, in seconds, when ``database.lock_timeout`` says nothing.
LOCK_TIMEOUT_DEFAULT = 30.0
#: The accepted range for a configured ``database.lock_timeout``.
LOCK_TIMEOUT_MIN = 5.0
LOCK_TIMEOUT_MAX = 300.0
#: The value that switches the per-statement lock wait off entirely.
LOCK_TIMEOUT_DISABLED = 0.0


def lock_timeout(database: dict | None) -> float:
    """The per-statement row-lock wait for a node's *database* block, in seconds.

    ``lock_timeout`` sets it. :data:`LOCK_TIMEOUT_DEFAULT` stands in for an absent or non-numeric
    value, :data:`LOCK_TIMEOUT_DISABLED` (0) switches the wait off, and every other value is clamped
    to :data:`LOCK_TIMEOUT_MIN` .. :data:`LOCK_TIMEOUT_MAX`.
    """
    database = database or {}
    try:
        timeout = float(database.get('lock_timeout', LOCK_TIMEOUT_DEFAULT))
    except (TypeError, ValueError):
        timeout = LOCK_TIMEOUT_DEFAULT
    if not math.isfinite(timeout):
        timeout = LOCK_TIMEOUT_DEFAULT
    if timeout == LOCK_TIMEOUT_DISABLED:
        return LOCK_TIMEOUT_DISABLED
    return min(max(timeout, LOCK_TIMEOUT_MIN), LOCK_TIMEOUT_MAX)


def lock_timeout_options(database: dict | None) -> dict[str, str]:
    """The psycopg connection kwargs that carry :func:`lock_timeout`; empty when the node disabled it.

    psycopg has no ``lock_timeout`` connect keyword, so it travels as the server GUC in ``options``,
    in milliseconds. A disabled wait sends no ``options`` kwarg at all.
    """
    timeout = lock_timeout(database)
    if timeout == LOCK_TIMEOUT_DISABLED:
        return {}
    return {'options': f"-c lock_timeout={int(round(timeout * 1000))}"}


#: The thread-name prefix of the default executor installed when ``executor_threads`` is set, so
#: its threads are recognisable in a stack dump (``dcssb_0``, not ``asyncio_0``).
EXECUTOR_THREAD_PREFIX = 'dcssb'


def cluster_pool_sizes(database: dict | None) -> tuple[int, int]:
    """The cluster pool's ``(min_size, max_size)``, read from main.yaml's ``database`` block.

    That block configures the cluster database when its url differs from the node's, so its
    ``pool_max`` IS the cluster pool's max and its ``pool_min`` its min — ``DEFAULT_POOL_MAX`` /
    :data:`POOL_SIZE_FLOOR` only when the block sets neither, and the min never above the max.
    """
    block = database or {}
    max_size = block.get('pool_max')
    max_size = DEFAULT_POOL_MAX if max_size is None else int(max_size)
    min_size = block.get('pool_min')
    min_size = POOL_SIZE_FLOOR if min_size is None else int(min_size)
    return min(min_size, max_size), max_size


def install_default_executor(database: dict | None) -> int | None:
    """Size asyncio's DEFAULT executor from a node's ``database`` block.

    asyncio has ONE default executor per loop and every ``asyncio.to_thread`` call in the process
    shares it — database work included. ``database.executor_threads`` sets its thread count; that is
    the ONLY thing this touch does. Without the key, nothing is installed and the interpreter's
    ``min(32, cpu_count + 4)`` executor stays in place, exactly as before the key existed.

    Returns the installed size, or ``None`` when the operator did not ask for one.
    """
    threads = (database or {}).get('executor_threads')
    if not threads:
        return None
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=int(threads), thread_name_prefix=EXECUTOR_THREAD_PREFIX))
    return int(threads)


class NodeImpl(Node):

    def __init__(self, name: str, config_dir: str = 'config', restarted: bool = False):
        super().__init__(name, config_dir, restarted)
        self.node = self  # to be able to address self.node
        self._public_ip: str | None = None
        self.bot_version = __version__[:__version__.rfind('.')]
        self.sub_version = int(__version__[__version__.rfind('.') + 1:])
        self.is_shutdown = asyncio.Event()
        self.rc = 0
        self.dcs_branch = None
        self._dcs_cfg_mtime: float | None = None
        self.all_nodes: dict[str, Node | None] = {self.name: self}
        self.suspect: dict[str, Node] = {}
        self.update_pending = False
        #: the ``(installed, latest)`` version pair of a pending MAJOR upgrade. Recorded while the LAUNCHER decides
        #: (see run.py), because the bot is what tells an operator about it (see BotService.setup_hook).
        self.major_upgrade: tuple[str, str] | None = None
        self.before_update: dict[str, Callable[[], Awaitable[Any]]] = {}
        self.after_update: dict[str, Callable[[], Awaitable[Any]]] = {}
        self.db_version = None
        #: the resources this node uses, as ``{resource_id: scope}`` — filled by register_resources() and followed by
        #: the federation loop, which is why it is a field and not a local
        self.resources: dict[str, str] = {}
        #: the last dependency-name mismatch logged per resource, as ``(dependents, running)``. The mismatch is a
        #: permanent misconfiguration and ``publish`` runs every five seconds, so it is logged once per distinct pair of
        #: sets and repeats drop to DEBUG.
        self._mismatch_logged: dict[str, tuple[frozenset, frozenset]] = {}
        #: whether a DCS installer is running right now. A shared installation's window must NOT be given back while
        #: it is: the window is what keeps the other clusters' servers down for the duration of the install.
        self.installer_running = False
        #: the in-flight record of a WHOLE update: cleared before the window is taken, set after the servers it stepped
        #: down are restored. What ``__aexit__`` waits on before it closes the pools.
        self.dcs_update_done = update_done_event(self)
        self.pool: ConnectionPool | None = None
        self.apool: AsyncConnectionPool | None = None
        self.cpool: AsyncConnectionPool | None = None
        self._heartbeat_conn: psycopg.AsyncConnection | None = None
        self._heartbeat_write_error = False
        self._master = None
        self._ready = False
        self._heartbeat_pool_errors = 0
        self._claimed_master =None

    @property
    def claimed_master(self) -> bool:
        # Observed role from heartbeat/election: may change before services are switched.
        return self._claimed_master

    def commit_claimed_master(self) -> None:
        # Publish the new role atomically to the rest of the process (services).
        self._master = self._claimed_master

    def _check_branch_version(self):
        try:
            import git

            try:
                with closing(git.Repo('.')) as repo:
                    state = _read_git_state(repo)
                    if state.detached:
                        # A pinned checkout is a decision, not a defect — and it has no branch name to
                        # ask for, which is what used to raise here and stop the bot during startup.
                        suffix = f' ({state.pinned})' if state.pinned else ''
                        self.log.info(f'- Pinned version detected{suffix}.')
                    elif state.branch == 'development':
                        self.log.info('- Development version detected.')
            except git.InvalidGitRepositoryError:
                if os.path.isdir('.git'):
                    self.log.warning('- Your installation is corrupt. Run repair.cmd.')
                else:
                    raise ImportError

        except ImportError:
            self.log.info('- ZIP installation detected.')

    async def _install_plugins(self):
        await asyncio.to_thread(self.install_plugins)
        self.plugins: list[str] = [x.lower() for x in self.config.get('plugins', DEFAULT_PLUGINS)]
        for plugin in [x.lower() for x in self.config.get('opt_plugins', [])]:
            if plugin not in self.plugins:
                self.plugins.append(plugin)
        # make sure, cloud is loaded last
        if 'cloud' in self.plugins:
            self.plugins.remove('cloud')
            self.plugins.append('cloud')

    async def _post_init(self):
        if 'DCS' in self.locals:
            await self.get_dcs_branch_and_version()
        await self.init_db()
        # Do we have a cluster?
        if len(self.all_nodes) > 1 or self.is_federation():
            self._claimed_master = await self.heartbeat()
            if self.is_shutdown.is_set():
                return
            self.commit_claimed_master()
            utils.safe_start(self.heartbeat_loop)
            self.log.info("- Starting as {} ...".format("Master" if self._master else "Agent"))
        else:
            self._claimed_master = True
            self.commit_claimed_master()
        if self._master:
            try:
                await self.update_db()
            except Exception as ex:
                self.log.exception(ex)
        await self.init_instances()
        await self.release_own_windows()
        await self.register_resources()
        utils.safe_start(self.federation_loop)

    async def __aenter__(self):
        if sys.platform == 'win32':
            from os import system
            system(f"title DCSServerBot v{self.bot_version}.{self.sub_version} - {self.node.name}")
        self.log.info(f'DCSServerBot v{self.bot_version}.{self.sub_version} starting up ...')

        # read locals
        self.locals = self.read_locals()

        # asyncio has ONE default executor per loop and every asyncio.to_thread call in this process
        # shares it (plugin install below already uses one). Size it before anything can lazily
        # create the interpreter's own; with no executor_threads configured, this touches nothing.
        install_default_executor(self.locals.get("database", self.config.get('database')))

        # check GIT and branch
        self._check_branch_version()

        # check Python-version
        self.log.info(f'- Python version {platform.python_version()} detected.')
        await self._check_python_version()

        # check UAC
        if utils.is_uac_enabled():
            self.log.warning('- You need to disable User Access Control (UAC) to allow some commands to run.')

        # install plugins
        await self._install_plugins()

        # Post-init processing
        await self._post_init()
        return self

    async def __aexit__(self, _type, _value, _traceback):
        await utils.safe_cancel(self.heartbeat_loop)
        await utils.safe_cancel(self.federation_loop)
        await self._await_in_flight_update()
        await self.release_windows()
        await self.close_db()

    async def _await_in_flight_update(self) -> None:
        """Wait, bounded, for a DCS update that is still running to finish before the database pools close.

        The installer runs in a thread, so cancelling the update task does not stop it: it keeps stepping servers
        down and restoring them, and every one of those steps reads the cluster pool. Waiting here is what keeps that
        cleanup from landing on a closed pool; the timeout is what keeps a stuck update from hanging the shutdown.
        """
        event = update_done_event(self)
        if event.is_set():
            return
        self.log.warning(f'- A DCS update is still in flight on node {self.name}: waiting up to '
                         f'{DCS_UPDATE_SHUTDOWN_WAIT:g}s for it to finish before the database closes.')
        try:
            await asyncio.wait_for(event.wait(), DCS_UPDATE_SHUTDOWN_WAIT)
        except asyncio.TimeoutError:
            self.log.warning(f'- The DCS update on node {self.name} did not finish in time, closing the database '
                             f'under it.')

    async def release_own_windows(self) -> None:
        """Clear the window rows a PREVIOUS session of this node left behind, and say so.

        A window's advisory lock is session-scoped, so a row naming this node while no session of it holds the lock
        is residue: the process that took it is gone and will never release it. Left in place it is read as a live
        window by every cluster sharing the installation — and by this node's own start gate, which then refuses to
        start anything on that installation for as long as this node keeps heartbeating.
        """
        try:
            released = await ResourceWindows(self).release_own()  # type: ignore[arg-type]  # a double has no cpool
        except Exception as ex:
            self.log.warning(f'- Could not check for leftover federation windows: {ex}')
            return
        for resource_id, action in released:
            self.log.warning(f'- Released a stale {action} window on {resource_id} '
                             f'left by a previous session of this node.')

    async def release_windows(self) -> None:
        """Give this node's windows back on a clean shutdown, so a restart does not find a lock nobody owns.

        Never while an installer is running: the window is the only thing keeping the other clusters' servers down,
        and dropping it mid-install is exactly how an installation gets corrupted. Such a window is left to expire
        with the process instead, which the lease handles by itself.
        """
        if self.installer_running:
            self.log.warning('- A DCS installer is still running: leaving its window open, it expires on its own.')
            return
        try:
            released = await ResourceWindows(self).release_own()  # type: ignore[arg-type]
        except Exception as ex:
            self.log.warning(f'- Could not release the federation window(s) on shutdown: {ex}')
            return
        for resource_id, action in released:
            self.log.info(f'- Released the {action} window on {resource_id} on shutdown.')

    @override
    @property
    def master(self) -> bool:
        return self._master

    @override
    @master.setter
    def master(self, value: bool):
        if self._master != value:
            self._master = value

    @override
    @property
    def public_ip(self) -> str | None:
        return self._public_ip

    @override
    @property
    def installation(self) -> str | None:
        inst = self.locals.get('DCS', {}).get('installation')
        return os.path.expandvars(inst) if inst else None

    @property
    def listen_address(self) -> str:
        return self.locals.get('listen_address', '127.0.0.1')

    @property
    def listen_port(self) -> Port:
        return Port(self.locals.get('listen_port', 10042), PortType.UDP)

    @property
    def heartbeat_timeout(self) -> int:
        return self.locals.get('cluster', {}).get('heartbeat_timeout', 20)

    @property
    def unregister_grace(self) -> int:
        heartbeat = self.locals.get('cluster', {}).get('heartbeat', 30)
        return max(self.locals.get('cluster', {}).get('unregister_grace', heartbeat * 2), heartbeat)

    def register_callback(self, what: str, name: str, func: Callable[[], Awaitable[Any]]):
        if what == 'before_dcs_update':
            self.before_update[name] = func
        else:
            self.after_update[name] = func

    def unregister_callback(self, what: str, name: str):
        if what == 'before_dcs_update':
            self.before_update.pop(name, None)
        else:
            self.after_update.pop(name, None)

    @override
    async def shutdown(self, rc: int = SHUTDOWN):
        self.rc = rc
        self.is_shutdown.set()

    @override
    async def restart(self):
        await self.shutdown(RESTART)

    @override
    def read_locals(self) -> dict:
        _locals = dict()
        config_file = os.path.join(self.config_dir, 'nodes.yaml')
        if os.path.exists(config_file):
            try:
                validation = self.node.config.get('validation', 'lazy')
                if validation in ['strict', 'lazy']:
                    schema_files = ['schemas/nodes_schema.yaml']
                    schema_files.extend([str(x) for x in Path('./extensions').rglob('*_schema.yaml')])
                    utils.validate(config_file, schema_files, raise_exception=(validation == 'strict'))
                data: dict = new_yaml().load(Path(config_file).read_text(encoding='utf-8'))
            except MarkedYAMLError as ex:
                raise YAMLError('config_file', ex)
            for node_name in data.keys():
                if node_name not in self.all_nodes:
                    self.all_nodes[node_name] = None
            node: dict | None = data.get(self.name)
            if not node:
                raise InstallationException(f'No configuration found for node {self.name} in {config_file}!')
            dirty = False
            #: The stamps to apply to THIS node's block on disk, each recorded as it is computed: the
            #: write below re-applies exactly these and touches no other block.
            secured_database_url: str | None = None
            removed_dcs_password = False
            dcs_user: str | None = None
            use_upnp_stamp: bool | None = None

            # check if we need to secure the database URL
            database_url = node.get('database', {}).get('url')
            if database_url:
                url = urlparse(database_url)
                if url.password and url.password != 'SECRET':
                    utils.set_password('database', unquote(url.password), self.config_dir)
                    port = url.port or 5432
                    secured_database_url = rebuild_url(
                        url, host=url.hostname, port=port, password='SECRET')
                    node['database']['url'] = secured_database_url
                    dirty = True
                    self.log.info("Database password found, removing it from config.")
            else:
                # if we have a cluster.pkl, rename that
                cluserdb_pkl = os.path.join(self.config_dir, '.secret', 'clusterdb.pkl')
                if os.path.exists(cluserdb_pkl):
                    database_pkl = os.path.join(self.config_dir, '.secret', 'database.pkl')
                    # remove existing target to ensure a clean move
                    if os.path.exists(database_pkl):
                        os.remove(database_pkl)
                    os.replace(cluserdb_pkl, database_pkl)

            if 'DCS' in node:
                password = node['DCS'].pop('dcs_password', node['DCS'].pop('password', None))
                if password:
                    dcs_user = node['DCS'].pop('dcs_user', node['DCS'].get('user'))
                    node['DCS']['user'] = dcs_user
                    utils.set_password('DCS', password, self.config_dir)
                    removed_dcs_password = True
                    dirty = True
            if not 'use_upnp' in node:
                use_upnp_stamp = utils.is_upnp_available()
                node['use_upnp'] = use_upnp_stamp
                dirty = True
            if dirty:
                def stamp_node_block(document: Any) -> None:
                    """Apply the stamps above to THIS node's block; every other block is left as it is."""
                    node_block = document.get(self.name)
                    if node_block is None:
                        raise ConfigWriteError(
                            f"nodes.yaml has no block for node '{self.name}'.")
                    if secured_database_url is not None:
                        node_block.setdefault('database', {})['url'] = secured_database_url
                    if removed_dcs_password:
                        dcs_block = node_block.get('DCS')
                        if isinstance(dcs_block, dict):
                            dcs_block.pop('dcs_password', None)
                            dcs_block.pop('password', None)
                            if dcs_user is not None:
                                dcs_block['user'] = dcs_user
                    if use_upnp_stamp is not None:
                        node_block['use_upnp'] = use_upnp_stamp

                # No schema check: the node schema validates the WHOLE document, so a fault in another
                # node's block would refuse this edit.
                configwrite.patch_config_file(config_file, stamp_node_block, schemas=None)
            return node
        raise InstallationException(f"No {config_file} found. Exiting.")

    def get_database_urls(self):
        cpool_url = self.config.get("database", self.locals.get('database'))['url']
        lpool_url = self.locals.get("database", self.config.get('database'))['url']

        try:
            lpool_pwd = utils.get_password('database', self.config_dir)
        except ValueError:
            self.log.critical(
                "Please replace the SECRET keyword in your database URL with a password!"
            )
            exit(SHUTDOWN)

        if cpool_url != lpool_url:
            try:
                cpool_pwd = utils.get_password('clusterdb', self.config_dir)
            except ValueError:
                self.log.critical(
                    "Please replace the SECRET keyword in your database URL in main.yaml with a password!"
                )
                exit(SHUTDOWN)
        else:
            cpool_pwd = lpool_pwd

        cpool_url = cpool_url.replace('SECRET', quote(cpool_pwd) or '')
        lpool_url = lpool_url.replace('SECRET', quote(lpool_pwd) or '')
        return cpool_url, lpool_url

    async def _check_python_version(self):
        version = platform.python_version()
        latest_python_version = await utils.get_latest_python_version(self, version)
        if latest_python_version:
            if not latest_python_version['isMaintained']:
                latest_python_version = await utils.get_latest_python_version(self)
                if latest_python_version:
                    recommended = latest_python_version['latest']['name']
                    self.log.warning(
                        f"Your Python version {parse(version).major} is EOL. Please upgrade to {recommended}."
                    )
                else:
                    self.log.warning(
                        f"Your Python version {parse(version).major} is EOL. "
                        f"Please upgrade to a supported version."
                    )
            elif latest_python_version['isEoas']:
                self.log.debug(f"  => Your Python version is EOS and will be unsupported "
                               f"as of {latest_python_version['eolFrom']}.")
            elif parse(latest_python_version['latest']['name']) > parse(version):
                recommended = latest_python_version['latest']['name']
                self.log.warning(
                    f"Your Python version {version} is outdated. Please upgrade to {recommended}."
                )

    async def _check_postgres_version(self, version: str | None = None, *, name: str | None = None):
        name = f"{name}: " if name else ""
        latest_pg_version = await utils.get_latest_postgres_version(self, version)
        if version and latest_pg_version:
            eol_date = datetime.strptime(latest_pg_version['eolDate'], '%Y-%m-%d')
            latest_minor = latest_pg_version['latestMinor']
            if eol_date < datetime.now():
                latest_pg_version = await utils.get_latest_postgres_version(self)
                if latest_pg_version:
                    recommended = latest_pg_version['major'] + '.' + latest_pg_version['latestMinor']
                    self.log.warning(
                        f"{name}Your PostgreSQL version {parse(version).major} is EOL. "
                        f"Please upgrade to {recommended}."
                    )
                else:
                    self.log.warning(
                        f"{name}Your PostgreSQL version {parse(version).major} is EOL. "
                        f"Please upgrade to a supported version."
                    )
            elif int(latest_minor) > parse(version).minor:
                recommended = latest_pg_version['major'] + '.' + latest_pg_version['latestMinor']
                self.log.warning(
                    f"{name}Your PostgreSQL version {version} is outdated. Please upgrade to {recommended}."
                )

    async def init_db(self):
        async def check_db(url: str) -> str | None:
            max_attempts = self.locals.get("database", self.config.get('database')).get('max_retries', 10)
            for attempt in range(max_attempts + 1):
                try:
                    aconn = await psycopg.AsyncConnection.connect(url, connect_timeout=5)
                    async with aconn:
                        cursor = await aconn.execute("""
                            SELECT (current_setting('server_version_num')::int / 10000) 
                                   || '.' || 
                                   (current_setting('server_version_num')::int % 100) AS version
                        """)
                        return (await cursor.fetchone())[0]
                except ConnectionTimeout:
                    if attempt < max_attempts:
                        self.log.warning("- Database not available (yet), trying again ...")
                        continue
                    raise
            # we will never be here
            return None

        cpool_url, lpool_url = self.get_database_urls()
        version = await check_db(lpool_url)

        if lpool_url != cpool_url:
            await self._check_postgres_version(version, name="nodes.yaml")
            version = await check_db(cpool_url)
            await self._check_postgres_version(version, name="main.yaml")
        else:
            await self._check_postgres_version(version)

        self.log.info(f"- Connection to PostgreSQL {version} established.")

        database = self.locals.get("database", self.config.get('database')) or {}
        cluster_database = self.config.get('database') or {}
        pool_min = database.get('pool_min', 10)
        pool_max = database.get('pool_max', DEFAULT_POOL_MAX)
        # Unset (or an explicit null) derives the size from pool_max; a set key wins unchanged.
        pool_max_sync = database.get('pool_max_sync')
        pool_max_sync = derived_pool_max_sync(pool_max) if pool_max_sync is None else pool_max_sync
        # The cluster pool connects to main.yaml's database url, so that block sizes it.
        cluster_pool_min, cluster_pool_max = cluster_pool_sizes(cluster_database)
        max_idle = database.get('max_idle', 10 * 60.0)
        max_waiting = database.get('max_waiting', 0)
        num_workers = database.get('num_workers')
        if num_workers is None:
            # Unchanged default: half the pool's maximum size.
            num_workers = pool_max // 2
        timeout = pool_timeout(self.locals)
        lock_options = lock_timeout_options(database)
        self.log.debug("- Initializing database pools ...")
        self.pool = ConnectionPool(lpool_url, name="SyncPool", min_size=2, max_size=pool_max_sync,
                                   check=ConnectionPool.check_connection, max_idle=max_idle, timeout=timeout,
                                   open=False,
                                   kwargs={
                                       'application_name': f"DCSSB:{self.name}/SyncPool",
                                       'connect_timeout': 10,
                                       'keepalives': 1,
                                       'keepalives_idle': 30,
                                       'keepalives_interval': 10,
                                       'keepalives_count': 3,
                                       **lock_options}
                                   )
        self.pool.open()
        _sync_pools.append(self.pool)

        self.apool = AsyncConnectionPool(
            conninfo=lpool_url, name="AsyncPool", min_size=pool_min, max_size=pool_max,
            check=AsyncConnectionPool.check_connection, max_idle=max_idle, timeout=timeout,
            num_workers=num_workers, max_waiting=max_waiting, open=False,
            kwargs = {
                'application_name': f"DCSSB:{self.name}/AsyncPool",
                'connect_timeout': 10,
                'keepalives': 1,
                'keepalives_idle': 30,
                'keepalives_interval': 10,
                'keepalives_count': 3,
                **lock_options
            }
        )
        await self.apool.open()

        # initialize the cluster pool
        if urlparse(lpool_url).path != urlparse(cpool_url).path:
            self.log.info("- Federation detected.")
            # create the fast cluster pool
            self.cpool = AsyncConnectionPool(
                conninfo=cpool_url, name="ClusterPool", min_size=cluster_pool_min,
                max_size=cluster_pool_max,
                check=AsyncConnectionPool.check_connection, max_idle=max_idle, timeout=timeout, open=False,
                kwargs={
                    'application_name': f"DCSSB:{self.name}/ClusterPool",
                    'connect_timeout': 10,
                    'keepalives': 1,
                    'keepalives_idle': 30,
                    'keepalives_interval': 10,
                    'keepalives_count': 3,
                    **lock_options}
            )
            await self.cpool.open()
        else:
            self.cpool = self.apool

        self.log.debug("- Database pools initialized.")

    def is_federation(self):
        return self.apool != self.cpool

    async def close_db(self):
        await self._drop_heartbeat_conn(log_exception=True)
        if self.pool and not self.pool.closed:
            try:
                self.pool.close()
            except Exception as ex:
                self.log.exception(ex)
        if self.apool and not self.apool.closed:
            try:
                await self.apool.close()
            except Exception as ex:
                self.log.exception(ex)
        if not self.cpool.closed:
            try:
                await self.cpool.close()
            except Exception as ex:
                self.log.exception(ex)

    async def init_instances(self):
        grouped = defaultdict(list)
        for instance_name, server_name in utils.findDCSInstances().items():
            if instance_name in self.locals.get('instances', []):
                grouped[server_name].append(instance_name)
        duplicates = {
            server_name: instances
            for server_name, instances in grouped.items()
            if server_name != 'n/a' and len(instances) > 1
        }
        for server_name, instances in duplicates.items():
            self.log.warning("Duplicate server \"{}\" defined in instance {}!".format(
                server_name, ', '.join(instances)))
        # remove stale instances before node start to avoid duplicates
        config_file = os.path.join(self.config_dir, 'nodes.yaml')
        instance_configs = self.locals.pop('instances', {})
        # rows of instances absent from this node's nodes.yaml block are deleted; rows of
        # configured instances keep their stored server_name across the boot
        async with self.apool.connection() as conn:
            if instance_configs:
                await conn.execute("""
                    DELETE FROM instances WHERE node = %s AND instance <> ALL(%s)
                """, (self.name, list(instance_configs)))
            else:
                await conn.execute("""
                    DELETE FROM instances WHERE node = %s
                """, (self.name,))
        # initialize the nodes
        initialized: list[Instance] = []
        for _name, _element in instance_configs.items():
            try:
                instance = self.instances[_name] = DataObjectFactory().new(InstanceImpl, node=self, name=_name, locals=_element)
                initialized.append(instance)
            except UniqueViolation:
                self.log.error(f"Instance \"{_name}\" can't be added."
                               f"There is an instance already with the same server name or bot port.")
            except Exception:
                self.log.error(f"Instance \"{_name}\" can't be added.", exc_info=True)

        def stamp_instance_ports(document: Any) -> None:
            """Make sure the necessary config is in THIS node's block; every other block is left as it is."""
            node_block = document.get(self.name)
            if node_block is None:
                raise ConfigWriteError(
                    f"nodes.yaml has no block for node '{self.name}'.")
            instances = node_block.get('instances')
            for instance in initialized:
                instance_config = instances.get(instance.name) if instances is not None else None
                if instance_config is None:
                    raise ConfigWriteError(
                        f"nodes.yaml has no instance '{instance.name}' for node '{self.name}'.")
                if 'dcs_port' not in instance_config:
                    instance_config['dcs_port'] = int(instance.dcs_port)
                if 'webgui_port' not in instance_config:
                    instance_config['webgui_port'] = int(instance.webgui_port)

        # No schema check: the node schema validates the WHOLE document, so a fault in another node's
        # block would refuse this edit. When no port has to be stamped the mutate is a no-op and the
        # primitive writes nothing, so a clean file is left exactly as it is.
        configwrite.patch_config_file(config_file, stamp_instance_ports, schemas=None)

    async def register_resources(self):
        """Declare this node's DCS installation in the federation registry.

        Automatic, never opt-in: whoever installs a second bot on one PC has no idea they just made two clusters
        share one installation, so the dependency cannot depend on anybody enabling it. Harmless without a federation
        — a single cluster simply registers its own resource — and it is the row that lets a *second* cluster see the
        sharing at all.

        Run twice per boot: once here, and again from ``ServiceBus.init_servers`` once ``instance.server`` is bound —
        ``server_name`` resolves the bound server first, so a rename between boots is registered under its current
        name. The registry upserts its rows and prunes the ones outside the new set, so the repeat is safe.
        """
        if not self.installation:
            return
        try:
            identity = utils.ResourceIdentity.of(self.installation, 'dcs_installation')
            servers = _dependent_names(self.instances.values())
            await ResourceRegistry(self).register(
                identity, dependents=[('server', name) for name in servers])
            self.resources[identity.id] = scope_of(identity.resource_type)
            self.log.info(f'- Resource {identity.path} registered ({len(servers)} server(s) depend on it).')
        except Exception as ex:
            # Deliberately not fatal: this reports and coordinates, it is not a precondition for running servers. An
            # ERROR line is the honest signal — a node that cannot register will not learn it must step down either.
            self.log.error(f'- Could not register the DCS installation as a federation resource: {ex}')

    async def update_db(self):
        rc = 0
        # Initialize the cluster tables ...
        async with self.cpool.connection() as conn:
            # check if there is an old database already
            cursor = await conn.execute("""
                SELECT tablename FROM pg_catalog.pg_tables 
                WHERE tablename IN ('cluster', 'nodes', 'files')
            """)
            tables = [x[0] async for x in cursor]
            # initial setup
            if len(tables) < 3:
                with open(os.path.join('sql', 'cluster.sql'), mode='r') as tables_sql:
                    for query in [
                        stmt.strip()
                        for stmt in sqlparse.split(tables_sql.read(), encoding='utf-8')
                        if stmt.strip()
                    ]:
                        self.log.debug(query.rstrip())
                        await conn.execute(query.rstrip())

        # initialize all other tables ...
        async with self.apool.connection() as conn:
            # check if there is an old database already
            cursor = await conn.execute("""
                SELECT tablename FROM pg_catalog.pg_tables WHERE tablename IN ('version', 'plugins')
            """)
            tables = [x[0] async for x in cursor]
            # initial setup
            if len(tables) == 0:
                self.log.info('- Creating Database ...')
                with open(os.path.join('sql', 'tables.sql'), mode='r') as tables_sql:
                    for query in [
                        stmt.strip()
                        for stmt in sqlparse.split(tables_sql.read(), encoding='utf-8')
                        if stmt.strip()
                    ]:
                        self.log.debug(query.rstrip())
                        await cursor.execute(query.rstrip())
                self.log.info('- Database created.')
            else:
                # version table missing (DB version <= 1.4)
                if 'version' not in tables:
                    await conn.execute("CREATE TABLE IF NOT EXISTS version (version TEXT PRIMARY KEY)")
                    await conn.execute("INSERT INTO version (version) VALUES ('v1.4')")
                cursor = await conn.execute('SELECT version FROM version')
                self.db_version = (await cursor.fetchone())[0]
                while os.path.exists(f'sql/update_{self.db_version}.sql'):
                    old_version = self.db_version
                    with open(os.path.join('sql', f'update_{self.db_version}.sql'), mode='r') as tables_sql:
                        for query in [
                            stmt.strip()
                            for stmt in sqlparse.split(tables_sql.read(), encoding='utf-8')
                            if stmt.strip()
                        ]:
                            self.log.debug(query.rstrip())
                            await conn.execute(query.rstrip())
                    cursor = await conn.execute('SELECT version FROM version')
                    self.db_version = (await cursor.fetchone())[0]
                    rc = await asyncio.to_thread(migrate, self.node, old_version, self.db_version)
                    if rc != -2:
                        self.log.info(f'- Database upgraded from {old_version} to {self.db_version}.')
        if rc in [-1, -2]:
            sys.exit(rc)

    def install_plugins(self):
        for file in Path('plugins').glob('*.zip'):
            path = file.__str__()
            self.log.info('- Unpacking plugin "{}" ...'.format(os.path.basename(path).replace('.zip', '')))
            shutil.unpack_archive(path, '{}'.format(path.replace('.zip', '')))
            os.remove(path)

    async def _upgrade_pending_git(self) -> bool:
        import git

        try:
            with closing(git.Repo('.')) as repo:
                if _read_git_state(repo).detached:
                    # PINNED (a release tag is checked out): there is no branch to follow, so git
                    # alone cannot answer this — but a newer RELEASE may still exist, and the operator
                    # has to be able to see it, because ``/node upgrade`` is what offers to move back
                    # onto the update stream. The version check needs no git at all, so it answers
                    # this case too.
                    return await self._upgrade_pending_release()
                origin = repo.remotes.origin
                origin.fetch()
                state = _read_git_state(repo)     # the fetch moved the remote refs, not HEAD
                if state.target and state.target != state.current:
                    return True
        except git.InvalidGitRepositoryError:
            return await self._upgrade_pending_zip()
        except git.GitCommandError as ex:
            self.log.error('  => Autoupdate failed!')
            changed_files = set()
            # Add staged changes
            for item in repo.index.diff(None):
                changed_files.add(item.a_path)
            # Add unstaged changes
            for item in repo.head.commit.diff(None):
                changed_files.add(item.a_path)
            if changed_files:
                self.log.error('     Please revert back the changes in these files:')
                for path in changed_files:
                    self.log.error(f'     ./{path}')
            else:
                self.log.error(ex)
        except ValueError as ex:
            self.log.error(ex)
        return False

    async def _github_json(self, url: str, what: str) -> Any | None:
        """GET *url* as JSON, or ``None`` when it could not be read — SAYING WHY in the log.

        ``None`` is "unknown", never "nothing to do". An update check that was refused or that timed
        out has to be visible as a failed check: reported as an installation with nothing waiting, a
        rate-limited node looks exactly like a current one and never updates again.
        """
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, proxy=self.proxy, proxy_auth=self.proxy_auth,
                                       timeout=aiohttp.ClientTimeout(total=GITHUB_CHECK_TIMEOUT)) as response:
                    if response.status == 403:
                        self.log.warning(f'- GitHub refused the check for {what} (anonymous rate limit '
                                         f'exhausted): whether an update is available is UNKNOWN.')
                        return None
                    response.raise_for_status()
                    return await response.json(content_type=None)
        except Exception as ex:
            self.log.warning(f'- Could not check {what}: {ex}')
            return None

    async def _upgrade_pending_release(self) -> bool:
        """Whether a RELEASE newer than this installation exists.

        The question a PINNED checkout has to ask: it follows no branch, so a tag is the only thing it
        could move to — and leaving the pin is the operator's decision, not this check's.
        """
        result = await self._github_json(REPO_URL, 'the release list')
        if not isinstance(result, list) or not result:
            if result is not None:
                self.log.error(f"Corrupt response from GitHub: {repr(result)}")
            return False
        try:
            latest_version = re.sub('^v', '', result[0]["tag_name"])
        except (KeyError, TypeError):
            self.log.error(f"Corrupt response from GitHub: {repr(result)}")
            return False
        current_version = re.sub('^v', '', __version__)
        return parse(latest_version) > parse(current_version)

    async def _main_branch_commit(self) -> str | None:
        """The commit the MAIN branch is on, or ``None`` when GitHub could not be read."""
        result = await self._github_json(BRANCH_URL.format(MAIN_BRANCH), f'the {MAIN_BRANCH} branch')
        if not isinstance(result, dict):
            if result is not None:
                self.log.warning(f'- GitHub answered the {MAIN_BRANCH} branch check without a commit.')
            return None
        try:
            return result['commit']['sha']
        except (KeyError, TypeError):
            self.log.warning(f'- GitHub answered the {MAIN_BRANCH} branch check without a commit.')
            return None

    async def _upgrade_pending_zip(self) -> bool:
        """Whether an installation that came from an ARCHIVE has a newer commit to move to.

        It follows the MAIN branch — the one ``update.py`` installs — and it has no history of its own,
        so the comparison is that branch's tip against the commit the last SUCCESSFUL update recorded
        (``version.sha``). No marker means no update has ever completed, so an update IS pending: that
        is the answer ``update.py`` gives for the same installation, and the two must not disagree.
        """
        target = await self._main_branch_commit()
        if not target:
            return False
        return target != read_version_marker()

    async def _latest_version(self) -> str | None:
        """The version number of the revision this install would move to, or ``None`` when it cannot be read.

        Two install kinds, two sources, and they are **not** interchangeable:

        * a checkout updates from its **branch**, so the number is the branch tip's own ``version.py`` — a branch
          carries no release tags, so the tag would answer a different question entirely;
        * an install that came from an **archive** (no checkout) follows the MAIN branch too, so the number is
          that branch's ``version.py``. Its release tag is NOT the answer: the branch moves between releases
          without moving the tag, and a feature release read as the old tag would be applied unattended.

        ``None`` means "could not be read", never "no update": the caller then keeps the previous behaviour and lets
        the update through — the safe direction, because a guess here could hold an update back for a version the
        install would never receive.
        """
        try:
            import git  # type: ignore[import-not-found]
        except ImportError:
            return await self._latest_version_main()
        try:
            repo = git.Repo('.')
        except git.InvalidGitRepositoryError:
            # no checkout at all: this install came from an archive and follows the main branch
            return await self._latest_version_main()
        try:
            with closing(repo) as repo:
                branch = repo.active_branch.name
                repo.remotes.origin.fetch()
                blob = repo.git.show(f'origin/{branch}:version.py')
            match = re.search(r'^__version__\s*=\s*[\'"]([^\'"]+)', blob, re.MULTILINE)
            return match.group(1) if match else None
        except Exception as ex:
            # A checkout updates from its branch, so the release tag is NOT the version it would move to: this
            # stays unknown rather than guessed.
            self.log.debug(f"Could not read the version of the remote branch: {ex}")
            return None

    async def _latest_version_main(self) -> str | None:
        """The version an ARCHIVE installation would move to: the MAIN branch's own ``version.py``.

        The branch is read raw because that file is the only place its version number lives — a
        branch publishes no tag, so there is nothing else to ask.
        """
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(BRANCH_VERSION_URL, proxy=self.proxy, proxy_auth=self.proxy_auth,
                                       timeout=aiohttp.ClientTimeout(total=GITHUB_CHECK_TIMEOUT)) as response:
                    response.raise_for_status()
                    blob = await response.text()
        except Exception as ex:
            self.log.warning(f"Could not read the version of the {MAIN_BRANCH} branch: {ex}")
            return None
        match = re.search(r'^__version__\s*=\s*[\'"]([^\'"]+)', blob, re.MULTILINE)
        return match.group(1) if match else None

    async def upgrade_versions(self) -> tuple[str, str] | None:
        """``(installed, latest)`` when an upgrade is pending AND both numbers could be read, else ``None``.

        ``upgrade_pending()`` stays the one definition of "a newer revision exists" — this is only for the rules
        that need the numbers. ``None`` means "no reason to hold the update back", never "there is no update".
        """
        if not await self.upgrade_pending():
            return None
        latest = await self._latest_version()
        return (__version__, latest) if latest else None

    @override
    async def upgrade_is_major(self) -> bool:
        """Whether an update is waiting AND it moves one of the first three version numbers.

        The pair is recorded on the node when it is: the launcher decides this before the bot exists, and the bot is
        what has to tell an operator (see ``BotService.setup_hook``).
        """
        versions = await self.upgrade_versions()
        if not versions or not utils.is_major_version_change(*versions):
            return False
        self.major_upgrade = versions
        return True

    @override
    async def upgrade_pending(self) -> bool:
        self.log.debug('- Checking for updates...')
        try:
            try:
                rc = await self._upgrade_pending_git()
            except ImportError:
                rc = await self._upgrade_pending_zip()
        except Exception as ex:
            self.log.exception(ex)
            raise
        if not rc:
            self.log.debug('- No update found for DCSServerBot.')
        return rc

    async def _upgrade(self, master: bool, conn: psycopg.AsyncConnection):
        # We do not want to run an upgrade if we are on a cloud drive. Just restart in this case.
        if not master and self.locals.get('cluster', {}).get('cloud_drive', True):
            self.log.debug("Upgrade: restart agent after master upgrade.")
            asyncio.create_task(self.restart())
            return

        if await self.upgrade_pending():
            if master:
                self.log.debug("Upgrade: set update pending to TRUE.")
                await conn.execute("""
                    UPDATE cluster
                    SET update_pending = TRUE
                    WHERE guild_id = %s
                """, (self.guild_id,))

            self.log.debug("Upgrade: launch update.py")
            asyncio.create_task(self.shutdown(UPDATE))
            return

        if master:
            self.log.debug("Upgrade: reset update pending to FALSE.")
            await conn.execute("""
                UPDATE cluster
                SET update_pending = FALSE,
                    version        = %s
                WHERE guild_id = %s
            """, (__version__, self.guild_id))

    @override
    async def upgrade(self):
        async with self.cpool.connection() as conn:
            await self._upgrade(self.master, conn)

    @override
    async def is_alive(self, timeout: int = 30) -> bool:
        return True

    @override
    async def get_dcs_branch_and_version(self) -> tuple[str, str]:
        cfg = os.path.join(self.installation, 'autoupdate.cfg')
        try:
            mtime = os.path.getmtime(cfg)
        except FileNotFoundError:
            self.log.critical(f"No DCS installation found at {self.installation}")
            exit(SHUTDOWN)

        if not self.dcs_branch or not self.dcs_version or mtime != self._dcs_cfg_mtime:
            old_version = self.dcs_version
            async with aiofiles.open(os.path.join(self.installation, 'autoupdate.cfg'), mode='r', encoding='utf8') as cfg:
                data = json.loads(await cfg.read())
            self.dcs_branch = data.get('branch', 'release')
            self.dcs_version = data['version']
            self._dcs_cfg_mtime = mtime
            if 'DEDICATED_SERVER' in await self.get_installed_modules():
                self.log.error("You're using the OLD dedicated server, which is deprecated.\n"
                               "Use /dcs update to update to the release branch.")
            if "openbeta" in self.dcs_branch:
                self.log.warning("You're running DCS OpenBeta, which is discontinued.\n"
                                 "Use /dcs update if you want to switch to the release branch.")
            if old_version and old_version != self.dcs_version and not self.master:
                from services.servicebus import ServiceBus

                await ServiceRegistry.get(ServiceBus).send_to_node({
                    "command": "rpc", "service": "ServiceBus",
                    "method": "set_remote_node_version",
                    "params": {"node": self.name, "dcs_version": self.dcs_version}
                })
        return self.dcs_branch, self.dcs_version

    async def update(self, warn_times: list[int], branch: str | None = None, version: str | None = None) -> int:

        async def do_update(branch: str, version: str | None = None) -> int:
            # disable any popup on the remote machine
            if sys.platform == 'win32':
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= (subprocess.STARTF_USESTDHANDLES | subprocess.STARTF_USESHOWWINDOW)
                startupinfo.wShowWindow = subprocess.SW_HIDE
                startupinfo.wShowWindow = subprocess.SW_HIDE
            else:
                startupinfo = None

            def run_subprocess() -> int:
                try:
                    try:
                        # we delete the downloads dir, as we do not want to click anything
                        utils.safe_rmtree(os.path.join(self.installation, '_downloads'))
                    except PermissionError:
                        self.log.warning("No permission to clean the _downloads directory, trying to update anyway ...")
                    # then do the update
                    cmd = [os.path.join(self.installation, 'bin', 'dcs_updater.exe'), '--quiet', 'update']
                    if version:
                        cmd.append(f"{version}@{branch}")
                    else:
                        cmd.append(f"@{branch}")

                    process = subprocess.run(
                        cmd, startupinfo=startupinfo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                    )
                    return process.returncode
                except Exception as ex:
                    self.log.exception(ex)
                    return -1

# TODO: optional version which uses the update wrapper (and can click the Delete button)
#
#            def run_subprocess() -> int:
#                if sys.platform != 'win32':
#                    raise NotImplementedError("DCS update is not yet supported on Linux")
#
#                if utils.is_uac_enabled():
#                    raise PermissionError("You need to disable UAC to run a DCS update.")
#
#                args = [
#                    "core/utils/updater_wrapper.py",
#                    "-d", os.path.normpath(self.installation),
#                    "update"
#                ]
#                if branch:
#                    args.extend(["-b", branch])
#                if version:
#                    args.extend(["-v", version])
#                cmdline = subprocess.list2cmdline(args)
#                return utils.run_elevated(
#                    sys.executable,
#                    os.getcwd(),
#                    cmdline
#                )

            # check if there is an update running already
            proc = next(utils.find_process("DCS_updater.exe"), None)
            if proc:
                self.log.info("- DCS Update already in progress, waiting ...")
                self.installer_running = True
                try:
                    while proc.is_running():
                        await asyncio.sleep(1)
                finally:
                    self.installer_running = False
                # assuming the update was a success
                rc = 0
            else:
                self.installer_running = True
                try:
                    rc = await asyncio.to_thread(run_subprocess)
                finally:
                    self.installer_running = False
            if branch and rc == 0:
                # check if the branch has been changed
                config = os.path.join(self.installation, 'autoupdate.cfg')
                with open(config, mode='r') as infile:
                    data = json.load(infile)
                if data['branch'] != branch:
                    data['branch'] = branch
                    with open(config, mode='w') as outfile:
                        json.dump(data, outfile, indent=2)
            return rc

        self.update_pending = True
        async with ServerMaintenanceManager(
                self.node,
                warn_times = warn_times,
                message = _('Server is going down for a DCS update in {}!')
        ):
            self.log.info(f"Updating {self.installation} ...")
            # call before_update hooks
            for callback in self.before_update.values():
                await callback()
            try:
                old_branch, old_version = await self.get_dcs_branch_and_version()
                if not branch:
                    branch = old_branch
                if not version:
                    version = await self.get_latest_version(branch)
                rc = await do_update(branch, version)
                if rc in [0, 350]:
                    self.dcs_branch = self.dcs_version = None
                    dcs_branch, dcs_version = await self.get_dcs_branch_and_version()
                    # if only the updater updated itself, run the update again
                    if old_branch == dcs_branch and old_version == dcs_version:
                        self.log.info("dcs_updater.exe updated to the latest version, now updating DCS World ...")
                        rc = await do_update(branch, version)
                        self.dcs_branch = self.dcs_version = None
                        await self.get_dcs_branch_and_version()
                        if rc not in [0, 350]:
                            return rc
                    # Patch DCS files
                    if not self.locals['DCS'].get('cloud', False) or self.master:
                        if self.locals['DCS'].get('desanitize', True):
                            utils.desanitize(self)
                        # init profanity filter, if needed
                        if any(
                                instance.server.locals.get('profanity_filter', False)
                                for instance in self.instances.values() if instance.server
                        ):
                            utils.init_profanity_filter(self)
                    self.log.info(f"{self.installation} updated to version {dcs_version}.")
                return rc
            finally:
                # call after_update hooks
                for callback in self.after_update.values():
                    await callback()
                self.update_pending = False

    @override
    async def dcs_repair(self, warn_times: list[int] = None, slow: bool | None = False,
                         check_extra_files: bool | None = False):

        async def do_repair() -> int:
            def run_subprocess() -> int:
                if sys.platform != 'win32':
                    raise NotImplementedError("DCS repair is not yet supported on Linux")

                if utils.is_uac_enabled():
                    raise PermissionError("You need to disable UAC to run a DCS repair.")

                args = [
                    "core/utils/updater_wrapper.py",
                    "-d", os.path.normpath(self.installation),
                    "repair"
                ]
                if slow:
                    args.append("-s")
                if check_extra_files:
                    args.append("-c")
                cmdline = subprocess.list2cmdline(args)
                return utils.run_elevated(
                    sys.executable,
                    os.getcwd(),
                    cmdline
                )

            # check if there is an update / repair running already
            proc = next(utils.find_process("DCS_updater.exe"), None)
            if proc:
                self.log.info("- DCS Update / repair in progress, waiting ...")
                while proc.is_running():
                    await asyncio.sleep(1)

            return await asyncio.to_thread(run_subprocess)

        self.update_pending = True
        async with ServerMaintenanceManager(
                self.node,
                warn_times = warn_times,
                message = _('Server is going down for maintenance in {}!')
        ):
            self.log.info(f"Repairing {self.installation} ...")
            # call before_update hooks
            for callback in self.before_update.values():
                await callback()
            try:
                rc = await do_repair()
                if rc == 0:
                    # Patch DCS files
                    if not self.locals['DCS'].get('cloud', False) or self.master:
                        if self.locals['DCS'].get('desanitize', True):
                            utils.desanitize(self)
                        # init profanity filter, if needed
                        if any(
                                instance.server.locals.get('profanity_filter', False)
                                for instance in self.instances.values() if instance.server
                        ):
                            utils.init_profanity_filter(self)
                    self.log.info(f"{self.installation} repaired.")
                    message = f"DCS World repaired on node {self.node.name}."
                else:
                    self.log.error(f"Repair of {self.installation} failed with code {rc}.")
                    message = f"DCS World repair failed on node {self.node.name} with code {rc}."
            except PermissionError:
                message = f"Could not desanitise DCS World on node {self.node.name} due to permission error."
                raise
            except Exception as ex:
                message = f"DCS World repair failed on node {self.node.name} with exception {ex}."
                raise
            finally:
                from services.servicebus import ServiceBus
                from services.bot import BotService

                # call after_update hooks
                for callback in self.after_update.values():
                    await callback()
                self.update_pending = False

                bus = ServiceRegistry.get(ServiceBus)
                await bus.send_to_node({
                    "command": "rpc",
                    "service": BotService.__name__,
                    "method": "audit",
                    "params": {
                        "message": message
                    }
                })

            return rc

    @override
    async def handle_module(self, what: str, module: str) -> int:
        if sys.platform == 'win32':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= (subprocess.STARTF_USESTDHANDLES | subprocess.STARTF_USESHOWWINDOW)
            startupinfo.wShowWindow = subprocess.SW_HIDE
        else:
            startupinfo = None

        def run_subprocess() -> int:
            p = subprocess.run(
                [os.path.join(self.installation, 'bin', 'dcs_updater.exe'), '--quiet', what, module],
                startupinfo=startupinfo
            )
            return p.returncode

        async with ServerMaintenanceManager(
                self.node,
                warn_times = [120, 60, 10],
                message = _('Server is going down to {what}'.format(what=what) + ' a module in {}!')
        ):
            return await asyncio.to_thread(run_subprocess)

    @override
    @cache_with_expiration(expiration=60)
    async def get_installed_modules(self) -> list[str]:
        with open(os.path.join(self.installation, 'autoupdate.cfg'), mode='r', encoding='utf8') as cfg:
            data = json.load(cfg)
        return data['modules']

    @override
    @cache_with_expiration(expiration=120)
    async def get_available_modules(self) -> list[str]:
        licenses = {
            "CAUCASUS_terrain",
            "NEVADA_terrain",
            "NORMANDY_terrain",
            "PERSIANGULF_terrain",
            "THECHANNEL_terrain",
            "SYRIA_terrain",
            "MARIANAISLANDS_terrain",
            "MARIANAISLANDSWWII_terrain",
            "FALKLANDS_terrain",
            "SINAIMAP_terrain",
            "KOLA_terrain",
            "AFGHANISTAN_terrain",
            "IRAQ_terrain",
            "GERMANYCW_terrain",
            "WWII-ARMOUR",
            "SUPERCARRIER"
        }
        user = self.locals['DCS'].get('user')
        if not user:
            return list(licenses)
        password = utils.get_password('DCS', self.config_dir)
        headers = {
            'User-Agent': 'DCS_Updater/'
        }
        async with aiohttp.ClientSession(headers=headers, connector=aiohttp.TCPConnector(
                ssl=ssl.create_default_context(cafile=certifi.where()))) as session:
            async with await session.post(LOGIN_URL, data={"login": user, "password": password}, proxy=self.proxy,
                                          proxy_auth=self.proxy_auth) as r1:
                if r1.status == 200:
                    async with session.get(LICENSES_URL) as r2:
                        if r2.status == 200:
                            all_licenses = (await r2.text(encoding='utf8')).split('<br>')[1:]
                            for lic in all_licenses:
                                if lic.endswith('_terrain'):
                                    licenses.add(lic)
                    async with session.get(LOGOUT_URL):
                        pass
        return list(licenses)

    @override
    @cache_with_expiration(expiration=120)
    async def get_available_dcs_versions(self, branch: str) -> list[str] | None:

        async def _get_latest_versions_no_auth() -> list[str] | None:
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(
                    ssl=ssl.create_default_context(cafile=certifi.where()))) as session:
                async with session.get(
                        UPDATER_URL.format(branch), proxy=self.proxy, proxy_auth=self.proxy_auth) as response:
                    if response.status == 200:
                        return [x['version'] for x in json.loads(gzip.decompress(await response.read()))['versions2']]
            return None

        async def _get_latest_versions_auth() -> list[str] | None:
            user = self.locals['DCS'].get('user')
            password = utils.get_password('DCS', self.config_dir)
            headers = {
                'User-Agent': 'DCS_Updater/'
            }
            async with aiohttp.ClientSession(headers=headers, connector=aiohttp.TCPConnector(
                    ssl=ssl.create_default_context(cafile=certifi.where()))) as session:
                async with await session.post(LOGIN_URL, data={"login": user, "password": password},
                                              proxy=self.proxy, proxy_auth=self.proxy_auth) as r1:
                    rc = None
                    if r1.status == 200:
                        async with await session.get(UPDATER_URL.format(branch)) as r2:
                            if r2.status == 200:
                                result = await r2.read()
                                try:
                                    rc = [x['version'] for x in json.loads(gzip.decompress(result))['versions2']]
                                except BadGzipFile:
                                    self.log.warning(f"ED response is not a GZIP: {result.decode('utf8')}")
                        async with await session.get(LOGOUT_URL):
                            pass
                return rc

        if not self.locals['DCS'].get('user'):
            return await _get_latest_versions_no_auth()
        else:
            return await _get_latest_versions_auth()

    @override
    async def get_latest_version(self, branch: str) -> str | None:
        versions = await self.get_available_dcs_versions(branch)
        return versions[-1] if versions else None

    async def register(self):
        self._public_ip = self.locals.get('public_ip')
        if not self._public_ip:
            self._public_ip = await utils.get_public_ip()
            self.log.info(f"- Public IP registered as: {self.public_ip}")
        if 'DCS' in self.locals:
            if self.locals['DCS'].get('autoupdate', False):
                if not self.locals['DCS'].get('cloud', False) or self.master:
                    utils.safe_start(self.autoupdate)
            else:
                new_version = await self.is_dcs_update_available()
                if new_version:
                    self.log.warning(
                        f"- Your DCS World version is outdated. Consider upgrading to version {new_version}.")

    async def unregister(self):
        async with self.cpool.connection() as conn:
            if self.master:
                cursor = await conn.execute("SELECT update_pending FROM cluster WHERE guild_id = %s",
                                            (self.guild_id,))
                row = await cursor.fetchone()
                update_pending = row and row[0]
            else:
                update_pending = False
            if not update_pending:
                await conn.execute("DELETE FROM nodes WHERE guild_id = %s AND node = %s", (self.guild_id, self.name))
        if 'DCS' in self.locals and self.locals['DCS'].get('autoupdate', False):
            if not self.locals['DCS'].get('cloud', False) or self.master:
                await utils.safe_cancel(self.autoupdate)

    async def _drop_heartbeat_conn(self, *, log_exception: bool = False) -> None:
        conn, self._heartbeat_conn = self._heartbeat_conn, None
        if not conn or conn.closed:
            return
        try:
            await conn.close()
        except Exception as ex:
            if log_exception:
                self.log.exception(ex)

    async def heartbeat(self) -> bool:
        lock_key = zlib.crc32(f"DCSSB:{self.guild_id}".encode("utf-8"))

        async def get_master_conn():
            # If we don't have a sticky connection or if it's closed, get a new one
            # No lock_timeout here: this sticky connection waits on pg_advisory_lock, which the lock_timeout
            # GUC of the node pools would abort.
            if not self._heartbeat_conn or self._heartbeat_conn.closed:
                self._heartbeat_conn = await psycopg.AsyncConnection.connect(
                    self.cpool.conninfo,
                    autocommit=True,
                    application_name=f"DCSSB:{self.name}",
                    connect_timeout=10,
                    keepalives=1,
                    keepalives_idle=30,
                    keepalives_interval=10,
                    keepalives_count=3
                )
            return self._heartbeat_conn

        async def handle_upgrade(master: str, *, holds_lock: bool) -> bool:
            if master == self.name:
                if not holds_lock:
                    cursor = await lock_conn.execute("SELECT pg_try_advisory_lock(%s)", (lock_key,))
                    holds_lock = (await cursor.fetchone())[0]
                    if not holds_lock:
                        self.log.debug("Heartbeat: master claim present, but lock not held yet (switch-over in progress).")
                        return False
                # The upgrade flag is set by THIS process before it stops for update.py, so a
                # heartbeat tick in that window would announce the upgrade while this tree is still
                # the OLD one: the agents restart onto old code and are restarted a second time by
                # their own version check once the update has landed. Announce only when the local
                # tree already IS the new version; the next start of this node announces instead.
                if self.is_shutdown.is_set():
                    return True
                try:
                    still_old = await self.upgrade_pending()
                except Exception as ex:
                    self.log.warning("Upgrade: could not check the local tree, delaying the cluster "
                                     "announcement: %s", ex)
                    return True
                if still_old:
                    self.log.debug("Upgrade: master tree is not updated yet, announcing from the next start.")
                    return True
                self.log.debug("Upgrade: Master => trigger agent upgrades")
                # let all other nodes upgrade themselve
                for node in await self.get_active_nodes():
                    data = {
                        "command": "rpc",
                        "object": "Node",
                        "method": "upgrade"
                    }
                    await conn.execute("""
                        INSERT INTO intercom (guild_id, node, data) VALUES (%s, %s, %s)
                    """, (self.guild_id, node, Json(data)))
                # clear the update flag
                await conn.execute("""
                    UPDATE cluster SET version = %s, update_pending = FALSE WHERE guild_id = %s
                """, (__version__, self.guild_id))
                return True
            elif await is_node_alive(master, 300 if self.slow_system else 180): # give the master time to upgrade
                self.log.debug("Upgrade: master => still upgrading")
                return False
            else:
                # A master dying mid-upgrade is the NORMAL case — it is restarting so its launcher can run
                # update.py. KEEP the upgrade intent: that flag is what tells every node to update, and clearing it
                # here silently abandons the upgrade for the whole cluster (the taker then writes its own, older
                # version into cluster.version, so nothing differs and nothing heals). The next master's own
                # heartbeat runs the master branch above — re-announcing it to every active node and only then
                # clearing the flag — one cycle later, so nothing can stay stuck.
                self.log.error("Master died during an upgrade. Taking over and keeping the upgrade intent, "
                               "so the next master re-announces it ...")
                # take over — update_pending deliberately left TRUE
                return await try_become_master()

        async def get_master() -> tuple[str | None, str | None, str, bool]:
            try:
                cursor = await conn.execute("""
                    SELECT master, takeover_requested_by, version, update_pending
                    FROM cluster
                    WHERE guild_id = %s
                """, (self.guild_id,))
                row = await cursor.fetchone()
                if row is None:
                    return None, None, __version__, False
                return row
            except psycopg.errors.UndefinedColumn:
                # add the column if missing
                await conn.rollback()
                async with conn.transaction():
                    await conn.execute("ALTER TABLE cluster ADD COLUMN IF NOT EXISTS takeover_requested_by TEXT NULL")
                return await get_master()

        async def is_node_alive(node: str, timeout: int) -> bool:
            if node == self.name:
                return True
            query = sql.SQL("""
                SELECT COUNT(*) FROM nodes 
                WHERE guild_id = %s AND node = %s 
                AND last_seen > (NOW() AT TIME ZONE 'UTC' - interval {interval})
            """).format(interval=sql.Literal(f"{timeout} seconds"))
            cursor = await conn.execute(query, (self.guild_id, node))
            return (await cursor.fetchone())[0] == 1

        async def request_takeover():
            # Make sure we are considered alive (on early takeovers due to preferred_master)
            await lock_conn.execute("""
                INSERT INTO nodes (guild_id, node) VALUES (%s, %s) 
                ON CONFLICT (guild_id, node) DO UPDATE 
                SET last_seen = (NOW() AT TIME ZONE 'UTC')
            """, (self.guild_id, self.name))
            # "Intent" signal only. Does NOT change cluster.master.
            await lock_conn.execute("""
                INSERT INTO cluster (guild_id, master, version, takeover_requested_by)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (guild_id) DO UPDATE
                SET takeover_requested_by = excluded.takeover_requested_by
            """, (self.guild_id, self.name, __version__, self.name))

        async def try_become_master(wait: bool = False) -> bool:
            if wait:
                await lock_conn.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
            else:
                cur = await lock_conn.execute("SELECT pg_try_advisory_lock(%s)", (lock_key,))
                got = (await cur.fetchone())[0]
                if not got:
                    return False

            await lock_conn.execute("""
                INSERT INTO cluster (guild_id, master, version, takeover_requested_by)
                VALUES (%s, %s, %s, NULL)
                ON CONFLICT (guild_id) DO UPDATE
                SET master = excluded.master, version=excluded.version, takeover_requested_by = NULL
            """, (self.guild_id, self.name, __version__))
            return True

        async def check_nodes():
            from services.bot import BotService
            from services.servicebus import ServiceBus

            all_nodes = set(self.all_nodes.keys())
            ready_nodes = await self.get_ready_nodes()
            # grace: only fence nodes whose last_seen is older than the grace budget
            stale_nodes = set(await self.get_active_nodes(self.unregister_grace))

            bus = cast(ServiceBus, ServiceRegistry.get(ServiceBus))
            bot = cast(BotService, ServiceRegistry.get(BotService))

            # check if suspect nodes came back again
            for node_name in {name: self.suspect[name] for name in ready_nodes if name in self.suspect}:
                node = self.suspect.pop(node_name)
                self.all_nodes[node.name] = node
                self.log.info(f"Node {node.name} is alive again, asking for registration ...")
                await bus.register_remote_servers(node)
                await bot.alert(
                    title=_("Node {node} is back up!").format(node=node.name),
                    message=_("Node {node} was re-added to the cluster.").format(node=node.name),
                    mention=False,
                    warn=False
                )

            # remove nodes that are no longer active
            for node_name in all_nodes - stale_nodes:
                # we are never part of the active nodes list
                if node_name == self.name:
                    continue
                node = self.all_nodes[node_name]
                # remove known inactive nodes
                if not node:
                    continue

                self.log.error(f"Node {node.name} is not responding.")
                await bus.unregister_remote_node(node)
                await bot.alert(
                    title=_("Node {node} is not responding").format(node=node.name),
                    message=_("Node {node} was unregistered from the cluster.").format(node=node.name)
                )
                self.suspect[node.name] = node

        cancelled = False
        try:
            # do not do any checks if we are supposed to shut down
            if self.node.is_shutdown.is_set():
                return self._master

            config = self.locals.get('cluster', {})
            lock_conn = await get_master_conn()

            # Check if this specific sticky session still holds the lock
            cursor = await lock_conn.execute("""
                SELECT granted FROM pg_locks
                WHERE locktype = 'advisory'
                  AND objid = %s
                  AND pid = pg_backend_pid()
            """, (lock_key, ))
            row = await cursor.fetchone()
            holds_lock = row[0] if row else False

            async with self.cpool.connection() as conn:
                try:
                    master, takeover_by, version, update_pending = await get_master()
                    # upgrade is pending
                    if update_pending:
                        return await handle_upgrade(master, holds_lock=holds_lock)

                    # We don't want to be a master
                    if config.get('no_master', False):
                        if master == self.name:
                            # step down
                            if holds_lock:
                                await lock_conn.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
                            await lock_conn.execute("DELETE FROM cluster WHERE guild_id = %s", (self.guild_id,))
                        elif not master:
                            self.log.critical("No Master found, waiting ...")
                        elif not await is_node_alive(master, config.get('heartbeat', 30)):
                            self.log.critical(f"Master node {master} is not alive, waiting ...")
                        return False

                    # I am the master
                    if master == self.name:

                        # Check if there is a pending takeover request
                        if takeover_by and takeover_by != self.name:
                            if await is_node_alive(takeover_by, config.get('heartbeat', 30)):
                                if holds_lock:
                                    self.log.info(f"Preferred takeover requested by {takeover_by}. "
                                                  f"Releasing master lock for handoff ...")
                                    await lock_conn.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
                                return False
                            else:
                                self.log.info(f"Preferred takeover requested by {takeover_by}. "
                                              f"Node {takeover_by} is not alive, ignoring request ...")
                                await lock_conn.execute("""
                                    UPDATE cluster SET takeover_requested_by = NULL WHERE guild_id = %s
                                """, (self.guild_id,))

                        # We are the master but do not have the lock yet
                        if not holds_lock:
                            # Try to grab the lock on the sticky connection
                            cursor = await lock_conn.execute("SELECT pg_try_advisory_lock(%s)", (lock_key, ))
                            got = (await cursor.fetchone())[0]
                            if not got and not await self.get_active_nodes():
                                self.log.warning("Master lock held with no live node — reclaiming it ...")
                                await lock_conn.execute("""
                                    SELECT pg_terminate_backend(pid)
                                    FROM pg_locks
                                    WHERE locktype = 'advisory' AND classid = 0 AND objid = %s
                                      AND pid <> pg_backend_pid()
                                """, (lock_key, ))
                                cursor = await lock_conn.execute("SELECT pg_try_advisory_lock(%s)", (lock_key, ))
                                got = (await cursor.fetchone())[0]
                            if not got:
                                self.log.info("  => Another node still holds the master lock, waiting ...")
                                return False

                        if parse(version) != parse(__version__):
                            if parse(version) > parse(__version__):
                                self.log.warning("We are the master, but the cluster seems to have a newer version.\n"
                                                 "Trying to fix that ...")
                            await self._upgrade(True, conn)
                            return True

                        await check_nodes()
                        return True

                    # Someone else is the master
                    elif master:
                        if holds_lock:
                            # We have the lock, but the table says someone else is master
                            await lock_conn.execute("SELECT pg_advisory_unlock(%s)", (lock_key, ))

                        if parse(version) > parse(__version__):
                            self.log.warning(f"This node uses DCSServerBot version {__version__} "
                                             f"where the master uses version {version}!\n"
                                             f"Trying to upgrade to the latest version ...")
                            await self._upgrade(False, conn)
                            return False

                        elif parse(version) < parse(__version__):
                            if await is_node_alive(master, config.get('heartbeat', 30)):
                                self.log.warning(f"This node uses DCSServerBot version {__version__} "
                                                 f"where the master uses version {version}!\n"
                                                 f"Check if autoupdate is enabled and if you are on the same branch!!")

                        if (takeover_by and takeover_by == self.name) or config.get('preferred_master', False):
                            await request_takeover()
                            return await try_become_master(wait=True)

                        if await is_node_alive(master, config.get('heartbeat', 30)):
                            return False

                    # No master or master is dead => try to take over
                    if await try_become_master():
                        self.log.info("No master found, taking over ...")
                        return True
                    return False

                except asyncio.CancelledError:
                    cancelled = True
                    raise
                except (UndefinedTable, UndefinedColumn):
                    raise
                except Exception as ex:
                    self.log.exception(ex)
                    raise

                finally:
                    if (not cancelled and not self.node.is_shutdown.is_set()
                            and self.cpool is not None and not self.cpool.closed):
                        try:
                            async with self.cpool.connection() as conn2:
                                await conn2.execute("""
                                    INSERT INTO nodes (guild_id, node, ready)
                                    VALUES (%s, %s, %s)
                                    ON CONFLICT (guild_id, node) DO UPDATE
                                        SET last_seen = (NOW() AT TIME ZONE 'UTC'),
                                            ready     = EXCLUDED.ready
                                """, (self.guild_id, self.name, self._ready))
                            self._heartbeat_write_error = False
                        except Exception as ex:
                            if not self._heartbeat_write_error:
                                self.log.warning(
                                    f"Could not refresh node liveness: {ex}. "
                                    f"Node unregistered after {self.unregister_grace}s!"
                                )
                                self._heartbeat_write_error = True

        except (UndefinedTable, UndefinedColumn):
            # We should only be here when the CLUSTER table does not exist or needs to be updated.
            # It will be created directly afterward.
            return True

    @tasks.loop(seconds=5.0)
    async def heartbeat_loop(self):
        try:
            self._claimed_master = await asyncio.wait_for(
                self.heartbeat(), timeout=self.heartbeat_timeout)
            self._heartbeat_pool_errors = 0
            if self.heartbeat_loop.seconds == 10.0:
                self.heartbeat_loop.change_interval(seconds=5.0)
        except (TimeoutError, asyncio.TimeoutError):
            self.log.warning(f"Heartbeat timeout after {self.heartbeat_timeout}s, "
                             f"dropping the connection and retrying ...")
            await self._drop_heartbeat_conn()
        except psycopg_pool.PoolTimeout:
            self._heartbeat_pool_errors += 1
            self.log.warning(f"Pool stats ({self._heartbeat_pool_errors}): {self.cpool.get_stats()!r}")
            if self.heartbeat_loop.seconds == 5.0:
                self.heartbeat_loop.change_interval(seconds=10.0)
            elif self._heartbeat_pool_errors >= 12:
                await self.restart()
        except FatalException as ex:
            self.log.critical(ex)
            exit(SHUTDOWN)
        except (psycopg.OperationalError, psycopg.InterfaceError) as ex:
            self.log.warning(f"Database connection error in heartbeat: {ex}")
            await self._drop_heartbeat_conn()
        except Exception as ex:
            self.log.exception(ex)
            await self.restart()

    async def get_active_nodes(self, timeout: int | None = None) -> list[str]:
        if timeout is None:
            timeout = self.locals.get('cluster', {}).get('heartbeat', 30)
        async with self.cpool.connection() as conn:
            query = sql.SQL("""
                SELECT node FROM nodes 
                WHERE guild_id = %s
                AND node <> %s
                AND last_seen > (NOW() AT TIME ZONE 'UTC' - interval {interval})
            """).format(interval=sql.Literal(f"{timeout} seconds"))
            cursor = await conn.execute(query, (self.guild_id, self.name))
            return [row[0] async for row in cursor]

    async def set_ready(self) -> None:
        """Mark this node as fully started (its services can serve RPCs)."""
        self._ready = True
        if self.cpool and not self.cpool.closed:
            async with self.cpool.connection() as conn:
                await conn.execute("""
                    UPDATE nodes SET ready = TRUE WHERE guild_id = %s AND node = %s
                """, (self.guild_id, self.name))

    async def get_ready_nodes(self) -> set[str]:
        async with self.cpool.connection() as conn:
            query = sql.SQL("""
                SELECT node FROM nodes 
                WHERE guild_id = %s
                AND node <> %s
                AND ready = TRUE
                AND last_seen > (NOW() AT TIME ZONE 'UTC' - interval {interval})
            """).format(interval=sql.Literal(f"{self.locals.get('cluster', {}).get('heartbeat', 30)} seconds"))
            cursor = await conn.execute(query, (self.guild_id, self.name))
            return {row[0] async for row in cursor}

    @override
    async def shell_command(self, cmd: str, timeout: int = 60) -> tuple[str, str] | None:
        def run_subprocess():
            proc = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            return proc.communicate(timeout=timeout)

        self.log.debug('Running shell-command: ' + cmd)
        try:
            stdout, stderr = await asyncio.to_thread(run_subprocess)
            return (stdout.decode('cp1252', 'ignore') if stdout else None,
                    stderr.decode('cp1252', 'ignore') if stderr else None)
        except subprocess.TimeoutExpired:
            raise TimeoutError()

    @override
    async def read_file(self, path: str) -> bytes | int:
        async def _read_file(path: str):
            if path.startswith('http'):
                async with aiohttp.ClientSession() as session:
                    async with session.get(path, proxy=self.proxy, proxy_auth=self.proxy_auth) as response:
                        if response.status == 200:
                            return await response.read()
                        else:
                            raise FileNotFoundError(path)
            else:
                async with aiofiles.open(path, mode='rb') as file:
                    return await file.read()

        path = os.path.expandvars(path)
        if self.node.master:
            return await _read_file(path)
        else:
            async with self.apool.connection() as conn:
                cursor = await conn.execute("""
                    INSERT INTO files (guild_id, name, data) 
                    VALUES (%s, %s, %s)
                    RETURNING id
                """, (self.guild_id, path, psycopg.Binary(await _read_file(path))))
                return (await cursor.fetchone())[0]

    @override
    async def read_file_window(self, path: str, *, length: int, offset: int | None = None,
                               behind: int | None = None) -> tuple[bytes, int, int | float] | tuple[int, int, int | float]:
        """A WINDOW of a file, its size and its identity — never the whole file (see :meth:`Node.read_file_window`).

        A read-only sibling of :meth:`read_file`. On the MASTER this node reads the window off its own
        disk with a ``seek`` and NOTHING crosses the wire; on an AGENT it writes ONLY the window into
        the same one-shot ``files`` drop-box row :meth:`read_file` uses and returns ``(row id, size,
        identity)`` so the master-side proxy can read-and-delete it — the transport is unchanged, only
        what travels in it is smaller. The proxy turns the id back into the bytes, so a console caller
        sees ``(bytes, size, identity)`` in either case.

        Exactly one of *offset* / *behind* names the window (``ValueError`` otherwise). ``length`` is
        CLAMPED to :data:`NODE_READ_WINDOW_MAX_BYTES` — the PRIMITIVE's own ceiling — so the window can
        never grow into a whole-file transfer whatever a caller asks. The size is the file's size AT
        READ TIME (the reader sees a truncation/rotation when ``size < offset``) and the identity is
        :func:`file_identity` (a value stable across an APPEND but changed by a REPLACEMENT, so a
        rotated log is detected even when the new file is already bigger than the old offset).
        """
        if (offset is None) == (behind is None):
            raise ValueError("read_file_window needs exactly one of 'offset' or 'behind'.")
        if length <= 0:
            raise ValueError("read_file_window needs a positive 'length'.")
        if offset is not None and offset < 0:
            raise ValueError("read_file_window needs a non-negative 'offset'.")
        # THE PRIMITIVE'S OWN CEILING: a window can never exceed it, whatever the caller asks.
        length = min(int(length), NODE_READ_WINDOW_MAX_BYTES)
        start_hint = int(offset) if offset is not None else 0
        behind_hint = int(behind) if behind is not None else None

        def _read_window() -> tuple[bytes, int, int | float]:
            st = os.stat(path)
            size = st.st_size
            if behind_hint is not None:
                end = max(0, min(behind_hint, size))
                start = max(0, end - length)
            else:
                start = min(start_hint, size)
                end = min(size, start + length)
            with open(path, 'rb') as file:
                file.seek(start)
                data = file.read(max(0, end - start))
            return data, size, file_identity(st)

        path = os.path.expandvars(path)
        data, size, identity = await asyncio.to_thread(_read_window)
        if self.node.master:
            return data, size, identity
        async with self.apool.connection() as conn:
            cursor = await conn.execute("""
                INSERT INTO files (guild_id, name, data) 
                VALUES (%s, %s, %s)
                RETURNING id
            """, (self.guild_id, path, psycopg.Binary(data)))
            return (await cursor.fetchone())[0], size, identity

    @override
    async def write_file(self, target: str, source: str | int, overwrite: bool = False) -> UploadStatus:
        """Write one file to *target* from a path, a URL or a staged ``files`` row.

        ``overwrite=False`` — the default every caller inherits — is an EXCLUSIVE CREATE: the
        destination is opened ``O_CREAT|O_EXCL``, so a file that appeared after any caller-side check
        is refused (:attr:`UploadStatus.FILE_EXISTS`) instead of truncated by the second writer. The
        existence check that follows is the early answer, never the guarantee. ``overwrite=True``
        keeps replacing the file, as it always did.

        A write that FAILS after the create removes the file this call created (never one it found),
        so the name stays free for a retry. A staged row is read, then consumed only after the bytes
        are on disk; a failed write keeps the row so the caller can retry with it.
        """
        if os.path.exists(target) and not overwrite:
            return UploadStatus.FILE_EXISTS

        if isinstance(source, str):
            if source.startswith('http'):
                async with aiohttp.ClientSession() as session:
                    async with session.get(source, proxy=self.proxy, proxy_auth=self.proxy_auth) as response:
                        if response.status == 200:
                            created = False
                            try:
                                # make sure the directory exists
                                os.makedirs(os.path.dirname(target), exist_ok=True)
                                async with aiofiles.open(target, mode=_write_mode(overwrite)) as outfile:
                                    created = not overwrite
                                    await outfile.write(await response.read())
                                    return UploadStatus.OK
                            except FileExistsError:
                                return UploadStatus.FILE_EXISTS
                            except Exception as ex:
                                self.log.error(ex)
                                if created:
                                    _discard_own_file(target, self.log)
                                return UploadStatus.WRITE_ERROR
                        else:
                            return UploadStatus.READ_ERROR
            elif self.node.master:
                created = False
                try:
                    if overwrite:
                        shutil.copy2(source, target)
                    else:
                        # O_EXCL: the copy refuses an occupied destination instead of replacing it
                        with open(target, 'xb') as out, open(source, 'rb') as src:
                            created = True
                            shutil.copyfileobj(src, out)
                        shutil.copystat(source, target)
                    return UploadStatus.OK
                except FileExistsError:
                    return UploadStatus.FILE_EXISTS
                except Exception as ex:
                    self.log.error(ex)
                    if created:
                        _discard_own_file(target, self.log)
                    return UploadStatus.WRITE_ERROR
            else:
                self.log.warning("Trying to write a file from an Agent to the Master node. This is not supported.")
                return UploadStatus.WRITE_ERROR
        else:
            async with self.apool.connection() as conn:
                cursor = await conn.execute("SELECT data FROM files WHERE id = %s", (source,), binary=True)
                data = (await cursor.fetchone())[0]
                created = False
                try:
                    async with aiofiles.open(target, mode=_write_mode(overwrite)) as out:
                        created = not overwrite
                        await out.write(data)
                except FileExistsError:
                    # the name is another writer's: the staged bytes cannot land under it, so the
                    # row is discarded exactly as a completed write discards it
                    await conn.execute("DELETE FROM files WHERE id = %s", (source,))
                    return UploadStatus.FILE_EXISTS
                except Exception as ex:
                    # the row STAYS: the bytes are still the caller's to retry with
                    self.log.error(ex)
                    if created:
                        _discard_own_file(target, self.log)
                    return UploadStatus.WRITE_ERROR
                # consume the staged row only AFTER the bytes are on disk
                await conn.execute("DELETE FROM files WHERE id = %s", (source,))
            return UploadStatus.OK

    @override
    async def list_directory(self, path: str, *, pattern: str | list[str] = '*',
                             order: SortOrder = SortOrder.DATE,
                             is_dir: bool = False, ignore: list[str] | None = None, traverse: bool = False
                             ) -> tuple[str, list[str]]:
        directory = Path(os.path.expandvars(path))
        ignore = ignore or []
        sort_key = os.path.getmtime if order == SortOrder.DATE else str
        if isinstance(pattern, str):
            pattern = [pattern]

        def filtered_files():
            for pat in pattern:
                for file in directory.rglob(pat) if traverse else directory.glob(pat):
                    if file.name in ignore or os.path.basename(file.parent) in ignore:
                        continue
                    if (file.is_dir() and is_dir) or (not is_dir and not file.is_dir()):
                        yield file

        ret = [f.as_posix() for f in sorted(filtered_files(), key=sort_key, reverse=sort_key != str)]
        return directory.as_posix(), ret

    @override
    async def list_files(self, path: str, *, pattern: str | list[str] = '*'
                         ) -> list[tuple[str, int, float]]:
        """The FILES matching *pattern*, each as ``(path, size, mtime)``, NEWEST FIRST.

        The local half of :meth:`Node.list_files`: a ``glob`` over the expanded directory, each match
        ``stat``-ed for its size and modification time, sorted by ``mtime`` DESCENDING. A directory
        that does not exist simply globs to nothing, so a missing log directory is an EMPTY list, not
        an error — the honest "there are no files to list" answer.
        """
        directory = Path(os.path.expandvars(path))
        if isinstance(pattern, str):
            pattern = [pattern]

        found: dict[str, tuple[str, int, float]] = {}
        for pat in pattern:
            for file in directory.glob(pat):
                if file.is_dir():
                    continue
                st = file.stat()
                found[file.as_posix()] = (file.as_posix(), int(st.st_size), float(st.st_mtime))
        return sorted(found.values(), key=lambda entry: entry[2], reverse=True)

    @override
    async def disk_space(self, path: str) -> tuple[int, int]:
        """``(total, free)`` of the filesystem holding *path*, measured on this node's disk.

        The measurement runs on the nearest EXISTING ancestor of *path* (a directory the first write
        creates does not exist yet), so the answer is the drive the write would land on. ``(0, 0)``
        — never an exception — is the answer when nothing measurable is found.
        """
        root = disk_root(path)
        if not root:
            return 0, 0
        try:
            total, free = get_drive_space(root)
        except (OSError, ValueError):
            return 0, 0
        return int(total), int(free)

    @override
    async def disk_usage(self) -> list[dict]:
        """Every FIXED drive of this node, each as ``{"drive", "total", "free"}``, TIGHTEST FIRST.

        The local half of :meth:`Node.disk_usage`: ``psutil.disk_partitions(all=False)`` names the
        mounts that are PHYSICAL devices, and each one is measured by ``get_drive_space`` — the same
        platform-correct call :meth:`disk_space` uses, so a console, an upload check and this list
        can never disagree about a drive's room.

        SKIPPED, each for its own reason: a mount whose options say it is REMOVABLE, a CD-ROM or a
        REMOTE share (a stick, a disc and a network folder are not room this node's files live on);
        a device spelled as a UNC share; a mount that cannot be measured; and a zero-size mount. A
        skipped drive is absent from the list — never a zero-total entry that would read as full. A
        volume mounted at two paths is listed ONCE (see ``_filesystem_id``): the same room twice is
        not two drives.
        """
        drives: list[dict] = []
        seen: set = set()
        for part in psutil.disk_partitions(all=False):
            opts = (part.opts or "").lower()
            if any(flag in opts for flag in UNUSABLE_MOUNT_FLAGS) \
                    or str(part.device).startswith(("\\\\", "//")):
                continue
            filesystem = _filesystem_id(part.mountpoint)
            if filesystem in seen:
                continue
            seen.add(filesystem)
            try:
                total, free = get_drive_space(part.mountpoint)
            except (OSError, ValueError):
                continue
            total, free = int(total), int(free)
            if total <= 0:
                continue
            drives.append({"drive": drive_label(part.mountpoint), "total": total,
                           "free": max(0, min(free, total))})
        drives.sort(key=lambda drive: drive["free"] / drive["total"])
        return drives

    @override
    async def create_directory(self, path: str):
        os.makedirs(path, exist_ok=True)

    @override
    async def remove_file(self, path: str):
        files = glob.glob(path)
        for file in files:
            os.remove(file)

    @override
    async def rename_file(self, old_name: str, new_name: str, *, force: bool | None = False):
        shutil.move(old_name, new_name, copy_function=shutil.copy2 if force else None)

    @override
    async def rename_server(self, server: Server, new_name: str):
        from services.servicebus import ServiceBus

        if not self.master:
            self.log.error(
                f"Rename request received for server {server.name} that should have gone to the master node!")
            return
        # update the ServiceBus
        ServiceRegistry.get(ServiceBus).rename_server(server, new_name)
        # change the proxy name for remote servers (ServerImpl will rename local ones)
        if server.is_remote:
            server.name = new_name

    @override
    async def is_dcs_update_available(self) -> str | None:
        branch, old_version = await self.get_dcs_branch_and_version()
        try:
            new_version = await self.get_latest_version(branch)
            if not new_version:
                self.log.debug("DCS update check failed, no version received from ED.")
            elif parse(old_version) < parse(new_version):
                return new_version
            elif new_version < old_version:
                self.log.warning(
                    f"Your current DCS version {old_version} has been reverted to version {new_version}."
                    f"You might want to manually downgrade the version.")
        except aiohttp.ClientError:
            self.log.warning("DCS update check failed, possible server outage at ED.")
        return None

    def resource_of_installation(self) -> str | None:
        """The resource id of this node's own DCS installation, or ``None`` when it has none registered.

        One installation per node in this slice, so there is at most one id to find; a node that could not identify
        its installation updates exactly as it did before the federation existed.
        """
        return next(iter(self.resources), None)

    async def federated_update(self, resource_id: str, *, branch: str | None = None, version: str | None = None,
                               warn_times: list[int] | None = None,
                               on_start: Callable[[], Awaitable[None]] | None = None) -> int:
        """Update the installation under a window, so every cluster sharing it stands down first.

        The advisory lock decides who runs the update: a node that does not get it has powered off nothing and simply
        returns — which is also the answer to two nodes seeing the update in the same second, since exactly one wins.

        This node's own servers are stopped through the SAME call a follower uses, and recorded the same way. One
        implementation of "stand down", not two — and as a side effect the maintenance context inside ``update()``
        then finds nothing in service and restarts nothing, so the single-cluster path and this one compose instead of
        fighting over who brings the servers back.

        :param on_start: called once the window is held and the shared installation is clear of running servers,
            immediately before the installer starts. Both refusal paths return before it, so a caller using it to
            report the start of an update never reports one that did not run.
        """
        protocol = ResourceWindowProtocol(self)
        scope = self.resources[resource_id]
        if not await protocol.windows.take(resource_id, 'update', scope):
            self.log.info(f"- Another cluster is updating {resource_id} right now, standing by.")
            return UPDATE_STOOD_BY
        # From here to the end, this process owns the resource's transition. Its own follower cycle must stay out of
        # it: the window is live and unacknowledged while this node steps down, and its ack is still in place while it
        # restores, so a poll running beside this method would step down and restore a second time — and audit it.
        owned = getattr(self, '_window_owned', None)
        if owned is None:
            owned = self._window_owned = set()
        owned.add(resource_id)
        try:
            await protocol.step_down(resource_id, scope, warn_times or [300, 120, 60])
            residue = await protocol.wait_for_clear(resource_id, WINDOW_WAIT)
            if residue:
                # Refuse and NAME it. The installer must not run under a live server, and the operator has to know
                # whose it is — "the update did not happen" without a reason is the failure this whole slice exists
                # to prevent.
                still_up = [f"{node} ({servers_up})" for _guild, node, servers_up, live
                            in await protocol.registry.members(resource_id) if live and servers_up]
                self.log.error(f"- Not updating {resource_id}: {residue} server(s) are still up "
                               f"[{', '.join(still_up)}]. Stop them and the next run will proceed.")
                return UPDATE_SERVERS_UP
            if on_start is not None:
                await on_start()
            return await self.update(warn_times=warn_times or [300, 120, 60], version=version, branch=branch)
        finally:
            # Released in this order on purpose: the window goes first, so followers can come back while this node
            # restores its own — and both happen even when the update raised. Each is BEST-EFFORT: at shutdown the
            # cluster pool may already be closed, and a cleanup failure must never replace the exception in flight.
            try:
                await protocol.windows.release(resource_id)
            except Exception as ex:
                self.log.warning(f"- Could not release the window on {resource_id}: {ex}")
            try:
                await protocol.restore(resource_id)
            except Exception as ex:
                self.log.warning(f"- Could not restore the servers on {resource_id} after the window: {ex}")
            owned.discard(resource_id)

    @override
    async def dcs_update(self, *, branch: str | None = None, version: str | None = None,
                         warn_times: list[int] = None, announce: bool | None = True,
                         actor: str | None = None):
        from services.bot import BotService
        from services.servicebus import ServiceBus

        # Every trigger — the autoupdate timer, a cron action, the website, /dcs update — ends up here, so the START
        # row is written here and nowhere else. It is written from the point the installer is about to run, never
        # earlier: a refused update must not claim it started.
        async def started() -> None:
            await send_audit(self, f"started an update to {update_target(branch, version)} of all DCS servers on "
                                   f"node {self.name}.", actor=actor)

        # from here until the finally, an update owns this node — the federated and the plain path both pass through
        done = update_done_event(self)
        done.clear()
        try:
            self.log.info('A new version of DCS World is available. Auto-updating ...')
            resource_id = self.resource_of_installation()
            if resource_id:
                rc = await self.federated_update(resource_id, branch=branch, version=version, warn_times=warn_times,
                                                 on_start=started)
            else:
                # no registered installation: nothing to coordinate, so the pre-federation behaviour is kept intact
                await started()
                rc = await self.update(warn_times=warn_times or [300, 120, 60], version=version, branch=branch)
            if rc == 0:
                await send_audit(self, f"DCS World updated to version {version} on node {self.node.name}.",
                                 actor=actor)
                bus = ServiceRegistry.get(ServiceBus)
                config = self.locals.get('DCS', {}).get('announce')
                if config and announce:
                    embed = discord.Embed(
                        colour=discord.Colour.blue(),
                        title=config.get(
                            'title', 'DCS has been updated to version {}!').format(version),
                        url=f"https://www.digitalcombatsimulator.com/en/news/changelog/stable/{version}/")
                    embed.description = config.get('description', 'The following servers have been updated:')
                    embed.set_thumbnail(url="https://forum.dcs.world/uploads/monthly_2023_10/"
                                            "icons_4.png.f3290f2c17710d5ab3d0ec5f1bf99064.png")
                    embed.add_field(name=_('Server'),
                                    value='\n'.join([
                                        f'- {x.display_name}' for x in bus.servers.values()
                                        if not x.is_remote and not x.hidden
                                    ]), inline=False)
                    embed.set_footer(
                        text=config.get('footer', 'Please make sure you update your DCS client to join!'))
                    params = {
                        "channel": config['channel'],
                        "embed": embed.to_dict()
                    }
                    if 'mention' in config:
                        params['mention'] = config['mention']
                    await bus.send_to_node({
                        "command": "rpc",
                        "service": BotService.__name__,
                        "method": "send_message",
                        "params": params
                    })
            else:
                if rc == UPDATE_STOOD_BY:
                    message = (f"DCS World update on node {self.name} did not run: another cluster is updating "
                               f"the shared DCS installation.")
                elif rc == UPDATE_SERVERS_UP:
                    message = (f"DCS World update on node {self.name} did not run: servers were still up on the "
                               f"shared DCS installation.")
                elif rc == 2:
                    message = f"DCS World update on node {self.name} was aborted (check disk space)!"
                elif rc in [3, 350]:
                    message = (f"DCS World has been updated to version {version} on node {self.name}.\n"
                               f"The updater has requested a **reboot** of the system!")
                else:
                    message = (f"DCS World could not be updated on node {self.name} due to an error ({rc}): "
                               f"{utils.get_win32_error_message(rc)}!")
                self.log.error(message)
                if rc not in (UPDATE_STOOD_BY, UPDATE_SERVERS_UP):
                    # the update did run: its END row names whatever the updater answered
                    await send_audit(self, message, actor=actor)
                await ServiceRegistry.get(ServiceBus).send_to_node({
                    "command": "rpc",
                    "service": BotService.__name__,
                    "method": "alert",
                    "params": {
                        "title": "DCS Update Issue",
                        "message": message
                    }
                })
            return rc
        finally:
            done.set()

    @override
    async def dcs_update_in_progress(self) -> bool:
        return not update_done_event(self).is_set()

    async def follow_resources(self) -> dict[str, str]:
        """One follower cycle over every resource this node uses, as ``{resource_id: what it did}``.

        Per resource, never one read for all of them: a resource this node cannot read must not stop it from following
        the others, and a node that shares two installations has to keep both straight.
        """
        actions: dict[str, str] = {}
        # A resource this process is itself taking through a window is skipped: ``federated_update`` drives that
        # step-down and restore, and a follow cycle running beside it would perform both a second time.
        owned = getattr(self, '_window_owned', ())
        for resource_id, scope in self.resources.items():
            if resource_id in owned:
                actions[resource_id] = 'held'
                continue
            try:
                actions[resource_id] = await ResourceWindowProtocol(self).follow(resource_id, scope)
            except Exception as ex:
                # One broken resource is not a reason to stop following the others, and the failure has to be visible:
                # a node that silently stops following will not step down for the next window either.
                self.log.exception(ex)
                actions[resource_id] = 'failed'
        return actions

    @tasks.loop(seconds=5.0)
    async def federation_loop(self):
        """Follow the shared resources: step this node's servers down for a window on one, or bring them back.

        A **poll**, not a LISTEN. The window row is the durable half of a window, and the case that matters most is a
        node that was *down* when the window opened — a notification can never reach it, and it is exactly the node
        that has to step down on its way back. So the poll is the mechanism that is always right, and a listener could
        later only make it quicker.
        """
        await self.follow_resources()

    def can_update(self):
        update_window = self.locals.get('DCS', {}).get('update_window')
        if update_window:
            now: datetime = datetime.now()
            tz = now.astimezone().tzinfo
            now = now.replace(tzinfo=tz)
            weekday = now.weekday()
            for period, daystate in update_window.items():  # type: str, str
                if period == 'timezone':
                    tz = ZoneInfo(daystate)
                    continue
                if len(daystate) != 7:
                    self.log.error(f"Error in nodes.yaml (update_window): {daystate} has to be 7 characters long!")
                    return False
                state = daystate[weekday]
                if utils.is_in_timeframe(now, period, tz):
                    return state.upper() == 'Y'
        return True

    @tasks.loop(minutes=5.0)
    async def autoupdate(self):
        # don't run if an update is currently running
        if self.update_pending or not self.can_update():
            return
        # Check if we are in the correct time window
        try:
            version = await self.is_dcs_update_available()
            if version:
                await self.dcs_update(version=version)

        except aiohttp.ClientError as ex:
            self.log.warning(ex)
        except Exception as ex:
            self.log.exception(ex)

    @autoupdate.before_loop
    async def before_autoupdate(self):
        from services.servicebus import ServiceBus

        # make sure the Scheduler does not interact
        self.update_pending = True
        # wait for all servers to be in a proper state
        while True:
            bus = ServiceRegistry.get(ServiceBus)
            if bus and bus.servers and all(server.status != Status.UNREGISTERED for server in bus.servers.values()):
                break
            await asyncio.sleep(1)

        # check for updates
        new_version = await self.is_dcs_update_available()
        if new_version and self.can_update():
            await self.dcs_update(version=new_version)
        self.update_pending = False

    @override
    async def add_instance(self, name: str, *, template: str = "") -> "Instance":
        from services.servicebus import ServiceBus

        config_file = os.path.join(self.config_dir, 'nodes.yaml')
        # The port mint below is a READ that has to agree with the write: it computes the free ports
        # from what is on disk now, so a writer landing in between would let two concurrent adds mint
        # the SAME ports for two instances. The revision pins the generation this add was computed
        # from, and ``patch_config_file`` refuses a write whose revision has moved since — the loser
        # raises ``StaleConfigRevision`` and retries against the newer file instead of overwriting.
        document_revision = configwrite.config_revision(config_file)
        with open(config_file, mode='r', encoding='utf-8') as infile:
            config = new_yaml().load(infile)

        max_bot_port = max_dcs_port = max_webgui_port = -1
        for node_name, node in self.all_nodes.items():
            if node:
                # the node is active
                for instance in node.instances.values():
                    if int(instance.bot_port) > max_bot_port:
                        max_bot_port = int(instance.bot_port)
                    if int(instance.dcs_port) > max_dcs_port:
                        max_dcs_port = int(instance.dcs_port)
                    if int(instance.webgui_port) > max_webgui_port:
                        max_webgui_port = int(instance.webgui_port)
            else:
                # the node is not active
                node = config.get(node_name)
                for instance in node.get('instances', {}).values():
                    if int(instance['bot_port']) > max_bot_port:
                        max_bot_port = int(instance['bot_port'])
                    if 'dcs_port' in instance and int(instance['dcs_port']) > max_dcs_port:
                        max_dcs_port = int(instance['dcs_port'])
                    if 'webgui_port' in instance and int(instance['webgui_port']) > max_webgui_port:
                        max_webgui_port = int(instance['webgui_port'])

        os.makedirs(os.path.join(SAVED_GAMES, name), exist_ok=True)
        instance = DataObjectFactory().new(InstanceImpl, node=self, name=name, locals={
            "bot_port": max_bot_port + 1 if max_bot_port != -1 else 6666,
            "dcs_port": max_dcs_port + 10 if max_dcs_port != -1 else 10308,
            "webgui_port": max_webgui_port + 2 if max_webgui_port != -1 else 8088
        })
        os.makedirs(os.path.join(instance.home, 'Config'), exist_ok=True)
        if template:
            # copy from a template
            _template = self.node.instances[template]
            files = [
                os.path.join(_template.home, 'Config', 'autoexec.cfg'),
                os.path.join(_template.home, 'Config', 'serverSettings.lua'),
                os.path.join(_template.home, 'Config', 'options.lua'),
                os.path.join(_template.home, 'Config', 'network.vault')
            ]
            # add SRS configuration
            if _template.extensions and _template.extensions.get('SRS'):
                srs_config = os.path.expandvars(_template.extensions['SRS']['config'])
                if os.path.basename(srs_config) == 'SRS.cfg':
                    files.append(os.path.expandvars(_template.extensions['SRS']['config']))
                else:
                    self.log.warnig("add_instance: SRS configuration not named SRS.cfg, skipping.")
            for file in files:
                if os.path.exists(file):
                    shutil.copy2(file, os.path.join(instance.home, 'Config'))
        else:
            files = [
                os.path.join(self.config_dir, 'autoexec.cfg'),
                os.path.join(self.config_dir, 'serverSettings.lua'),
                os.path.join(self.config_dir, 'options.lua')
            ]
            # copy default files if they exist
            for file in files:
                if os.path.exists(file):
                    shutil.copy2(file, os.path.join(instance.home, 'Config'))

        autoexec = Autoexec(instance=instance)
        autoexec.crash_report_mode = "silent"
        if not self.locals.get('use_upnp', True):
            net = autoexec.net or {}
            net |= {
                "use_upnp": False
            }
            autoexec.net = net

        def add_instance_to_document(document: Any) -> None:
            """Write the new instance into ITS node's block; every other block is left as it is."""
            node_block = document.get(self.name)
            if node_block is None:
                raise ConfigWriteError(
                    f"nodes.yaml has no block for node '{self.name}': instance "
                    f"'{instance.name}' cannot be added.")
            if 'instances' not in node_block:
                node_block['instances'] = {}
            node_block['instances'][instance.name] = {
                "home": instance.home,
                "bot_port": int(instance.bot_port)
            }

        # No schema check: the node schema's ``is_node`` rule resolves the candidate's instance names
        # against the ON-DISK nodes.yaml, and would refuse the name added here.
        configwrite.patch_config_file(config_file, add_instance_to_document, schemas=None,
                                      expect_revision=document_revision)

        bus = ServiceRegistry.get(ServiceBus)
        server = DataObjectFactory().new(ServerImpl, node=self.node, port=instance.bot_port, name='n/a', bus=bus)
        instance.server = server
        # we cannot use instance.dcs_port here as that would refer to the assigned serverSettings.lua already
        server.settings["port"] = int(instance.locals['dcs_port'])
        self.instances[instance.name] = instance
        bus.servers[server.name] = server
        if not self.master:
            await bus.send_init(server)
        return instance

    @override
    async def delete_instance(self, instance: Instance, remove_files: bool) -> None:
        config_file = os.path.join(self.config_dir, 'nodes.yaml')
        # The server's own name IS its key in servers.yaml, and the delete removes it there too. Read
        # BEFORE ``unregister_server`` clears the binding; an instance with no server has no name, and
        # the reserved blank marker 'n/a' is never a key.
        server_name = str(getattr(instance.server, 'name', '') or '')
        if not server_name or server_name == 'n/a':
            server_name = None

        def delete_instance_from_document(document: Any) -> None:
            """Drop the instance from ITS node's block; every other block is left as it is."""
            node_block = document.get(self.name)
            instances = node_block.get('instances') if node_block is not None else None
            if not instances or instance.name not in instances:
                raise ConfigWriteError(
                    f"nodes.yaml has no instance '{instance.name}' for node '{self.name}'.")
            instances.pop(instance.name)

        # No schema check: the node schema validates the WHOLE document, so a fault in another node's
        # block would refuse this edit.
        configwrite.patch_config_file(config_file, delete_instance_from_document, schemas=None)
        if server_name:
            self._remove_server_key(server_name)
        if instance.server:
            await self.unregister_server(instance.server)
        self.instances.pop(instance.name, None)
        async with self.apool.connection() as conn:
            await conn.execute("DELETE FROM instances WHERE instance = %s", (instance.name, ))
        if remove_files:
            shutil.rmtree(instance.home, ignore_errors=True)

    def _remove_server_key(self, server_name: str) -> None:
        """Drop ONE server's key from ``servers.yaml`` — the file is cluster-wide, so key-scoped.

        ``configwrite.patch_config_file`` loads, mutates and writes under the file's own lock, so every
        other server's block — and every comment — survives byte-identically. A key the file does not
        carry is a no-op, not an error; a node without a ``servers.yaml`` is left without one.

        No schema is passed: ``schemas/servers_schema.yaml`` validates the WHOLE document (one
        regex-keyed block per server), so a fault in another server's block would refuse this edit —
        the same reason the ``nodes.yaml`` writers pass none.
        """
        config_file = os.path.join(self.config_dir, 'servers.yaml')
        if not os.path.exists(config_file):
            return

        def pop_server_key(document: Any) -> None:
            document.pop(server_name, None)

        configwrite.patch_config_file(config_file, pop_server_key, schemas=None)

    @override
    async def rename_instance(self, instance: Instance, new_name: str) -> None:
        from services.bot import BotService

        def change_instance_in_config(data: dict):
            if self.node.name in data and instance.name in data[self.node.name]:
                data[self.node.name][new_name] = data[self.node.name].pop(instance.name)
            elif instance.name in data:
                data[new_name] = data.pop(instance.name)

        def rename_path(data) -> str:
            # Only replace if the string matches the path
            if os.path.exists(os.path.expandvars(data)):
                parts = Path(data).parts
                updated_parts = [new_name if part == instance.name else part for part in parts]
                return str(Path(*updated_parts))
            return data

        def change_instance_in_path(data):
            if isinstance(data, dict):
                for key, value in data.items():
                    data[key] = change_instance_in_path(value)
            elif isinstance(data, list):
                for index, item in enumerate(data):
                    data[index] = change_instance_in_path(item)
            elif isinstance(data, str):
                return rename_path(data)
            return data

        # disable autoscan
        if instance.server and instance.server.locals.get('autoscan', False):
            await asyncio.to_thread(instance.server.stop_observer)

        try:
            # test-rename it to make sure it works
            new_home = os.path.join(os.path.dirname(instance.home), new_name)
            os.rename(instance.home, new_home)
            os.rename(new_home, instance.home)

            # change the database
            async with self.apool.connection() as conn:
                await conn.execute("""
                    UPDATE instances SET instance = %s 
                    WHERE node = %s AND instance = %s
                """, (new_name, instance.node.name, instance.name, ))

            # rename missions in the missionlist
            if instance.server:
                missions_list = instance.server.settings['missionList']
                new_mission_list = []
                for mission in missions_list:
                    new_mission_list.append(rename_path(mission))
                instance.server.settings['missionList'] = new_mission_list

            # read nodes.yaml: the paths below are rewritten against the file system as it is BEFORE
            # the instance directory is renamed at the end of this method
            config_file = os.path.join(self.config_dir, 'nodes.yaml')
            with open(config_file, mode='r', encoding='utf-8') as infile:
                config = new_yaml().load(infile)

            node_block = config.get(self.name)
            instance_block = node_block.get('instances', {}).get(instance.name) if node_block else None
            if instance_block is None:
                raise ConfigWriteError(
                    f"nodes.yaml has no instance '{instance.name}' for node '{self.name}'.")

            # the paths of the instance's own block that name the instance directory
            missions_dir = instance_block.get('missions_dir')
            if missions_dir:
                instance.missions_dir = new_missions_dir = rename_path(missions_dir)
            else:
                instance.missions_dir = rename_path(instance.missions_dir)
                new_missions_dir = None
            new_extensions = instance_block.get('extensions')
            if new_extensions is not None:
                for name, extension in new_extensions.items():
                    change_instance_in_path(extension)

            # rename plugin configs
            for plugin in Path(os.path.join(self.config_dir, 'plugins')).glob('*.yaml'):
                data = new_yaml().load(plugin.read_text(encoding='utf-8'))
                change_instance_in_config(data)
                with plugin.open('w', encoding='utf-8') as outfile:
                    new_yaml().dump(data, outfile)

            # rename service configs
            for service in Path(os.path.join(self.config_dir, 'services')).glob('*.yaml'):
                data = new_yaml().load(service.read_text(encoding='utf-8'))
                change_instance_in_config(data)
                with service.open('w', encoding='utf-8') as outfile:
                    new_yaml().dump(data, outfile)

            # restart all services but the bot
            tasks = []
            for cls in ServiceRegistry.services().keys():
                service = ServiceRegistry.get(cls)
                if service and not isinstance(service, BotService):
                    tasks.append(service.stop())
            await utils.run_parallel_nofail(*tasks)

            # rename the directory
            os.rename(instance.home, new_home)
            # rename the instance
            old_name = instance.name
            instance.name = new_name
            instance.locals['home'] = new_home
            self.instances[new_name] = self.instances.pop(old_name)

            # write the new nodes.yaml
            def rename_instance_in_document(document: Any) -> None:
                """Move the instance's block to its new name; every other node is left as it is."""
                node_block = document.get(self.name)
                instances = node_block.get('instances') if node_block is not None else None
                if not instances or old_name not in instances:
                    raise ConfigWriteError(
                        f"nodes.yaml has no instance '{old_name}' for node '{self.name}'.")
                block = instances.pop(old_name)
                block['home'] = new_home
                if new_missions_dir is not None:
                    block['missions_dir'] = new_missions_dir
                if new_extensions is not None:
                    block['extensions'] = new_extensions
                instances[new_name] = block

            # No schema check: the node schema's ``is_node`` rule resolves the candidate's instance
            # names against the ON-DISK nodes.yaml, and would refuse the new name written here.
            configwrite.patch_config_file(config_file, rename_instance_in_document, schemas=None)

            # reload the bot service
            if self.master:
                bot = ServiceRegistry.get(BotService).bot
                await bot.reload()

            # and start all the rest up again
            tasks = []
            for cls in ServiceRegistry.services().keys():
                service = ServiceRegistry.get(cls)
                if service and not isinstance(service, BotService):
                    service.reload()
                    tasks.append(service.start())
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    self.log.exception(f"Failed to start service {list(ServiceRegistry.services().keys())[i]}")
        finally:
            # re-init the attached server instance
            if instance.server:
                await instance.server.reload()

    @override
    async def find_all_instances(self) -> dict[str, str]:
        return utils.findDCSInstances()

    @override
    async def migrate_server(self, server: Server, instance: Instance) -> None:
        from services.servicebus import ServiceBus

        await server.node.unregister_server(server)
        bus = ServiceRegistry.get(ServiceBus)
        server = DataObjectFactory().new(ServerImpl, node=self.node, port=instance.bot_port, name=server.name, bus=bus)
        instance.server = server
        bus.servers[server.name] = server
        if not self.master:
            await bus.send_init(server)
        server.status = Status.SHUTDOWN

    @override
    async def bind_server(self, instance_name: str, name: str, channels: dict | None = None) -> None:
        """Give an instance that carries NO server one, and name it — ``add_instance``'s tail.

        The instance keeps the ports its ``nodes.yaml`` block holds: nothing is minted here. Its
        ``server`` is a NEW blank server (the reserved name ``n/a``) created for THIS node's disk,
        registered on the bus and reported to the master (``send_init``) when this node is not the
        master. ``Server.rename`` then gives it its real name — its collision guard runs before any
        write, and a refused or failed rename leaves the instance unbound again rather than holding a
        blank server — followed by the channels.

        Refuses an unknown instance and an instance that already carries a server, naming it.

        Runs on the node that owns the instance: ``instance.server`` holds a server built for its own
        filesystem, and only that node can register it on the bus and hand it its DCS port.
        """
        from services.servicebus import ServiceBus

        instance = self.instances.get(instance_name)
        if instance is None:
            raise ValueError(f"Instance '{instance_name}' does not exist on node '{self.name}'.")
        bound = instance.server
        if bound is not None:
            raise ValueError(f"Instance '{instance_name}' already carries server "
                             f"'{getattr(bound, 'name', None) or 'an unnamed server'}'.")
        bus = ServiceRegistry.get(ServiceBus)
        server = DataObjectFactory().new(ServerImpl, node=self.node, port=instance.bot_port,
                                         name='n/a', bus=bus)
        instance.server = server
        # we cannot use instance.dcs_port here as that would refer to the server just bound
        dcs_port = (instance.locals or {}).get('dcs_port')
        if dcs_port:
            server.settings['port'] = int(dcs_port)
        bus.servers[server.name] = server
        try:
            # an agent reports the new server to the master before it is named
            if not self.master:
                await bus.send_init(server)
            await server.rename(name, update_settings=True)
        except Exception:
            # no half-state: the instance is left as it was found
            try:
                await server.unlink()
            except Exception:
                self.log.exception(
                    f"Could not unbind the server of instance '{instance_name}' after a failed "
                    f"bind.")
            bus.servers.pop(server.name, None)
            raise
        if channels:
            await server.update_channels(channels)

    @override
    async def unregister_server(self, server: Server) -> None:
        from services.servicebus import ServiceBus

        instance = server.instance
        instance.server = None
        ServiceRegistry.get(ServiceBus).servers.pop(server.name)

    @override
    async def install_plugin(self, plugin: str) -> bool:
        from services.bot import BotService
        from services.servicebus import ServiceBus

        if not self.master or plugin in self.plugins:
            return False

        # amend the main.yaml
        main_yaml = os.path.join(self.config_dir, 'main.yaml')
        data: dict = new_yaml().load(Path(main_yaml).read_text(encoding='utf-8'))
        if 'opt_plugins' not in data:
            data['opt_plugins'] = []
        data['opt_plugins'].append(plugin)
        with Path(main_yaml).open("w", encoding="utf-8") as file:
            new_yaml().dump(data, file)
        self.plugins.append(plugin)

        # install the plugin into all DCS servers
        if os.path.exists(os.path.join('plugins', plugin, 'lua')):
            for server in ServiceRegistry.get(ServiceBus).servers.values():
                await server.install_plugin(plugin)

        # load the plugin
        await ServiceRegistry.get(BotService).bot.load_plugin(plugin)
        return True

    @override
    async def uninstall_plugin(self, plugin: str) -> bool:
        from services.bot import BotService

        if not self.master or plugin not in self.plugins:
            return False
        main_yaml = os.path.join(self.config_dir, 'main.yaml')
        data: dict = new_yaml().load(Path(main_yaml).read_text(encoding='utf-8'))
        data['opt_plugins'].remove(plugin)
        with Path(main_yaml).open("w", encoding="utf-8") as file:
            new_yaml().dump(data, file)
        bot = ServiceRegistry.get(BotService).bot
        await bot.unload_plugin(plugin)
        self.plugins.remove(plugin)
        return True

    @override
    async def get_cpu_info(self, used: bool = True, export: bool = False) -> bytes | dict | int:
        from core.process import ProcessManager

        if export:
            if self.node.master:
                return ProcessManager().export_topology()
            else:
                async with self.apool.connection() as conn:
                    cursor = await conn.execute("""
                        INSERT INTO files (guild_id, name, data) 
                        VALUES (%s, %s, %s)
                        RETURNING id
                    """, (self.guild_id, 'cpuinfo.json', psycopg.Binary(json.dumps(ProcessManager().export_topology()).encode('utf-8'))))
                    return (await cursor.fetchone())[0]

        def create_image(used: bool) -> bytes:
            if used:
                return ProcessManager().visualize_usage()
            else:
                return ProcessManager().visualize_cache()

        if self.node.master:
            return create_image(used)
        else:
            async with self.apool.connection() as conn:
                cursor = await conn.execute("""
                    INSERT INTO files (guild_id, name, data) 
                    VALUES (%s, %s, %s)
                    RETURNING id
                """, (self.guild_id, 'cpuinfo', psycopg.Binary(create_image(used))))
                return (await cursor.fetchone())[0]

    @override
    async def info(self) -> dict:
        cpool_url, lpool_url = self.get_database_urls()

        node_dict = {
            "Node": self.node.name,
            "Listen Port": repr(self.node.listen_port),
            "Public IP": self.node.public_ip,
            "Bot Version": f"{self.node.bot_version}.{self.node.sub_version}",
            "DCS Branch": self.dcs_branch,
            "DCS Version": self.dcs_version,
            "OS": platform.system(),
            "OS Release": platform.version(),
            "CPU Name": get_cpu_name(),
            "CPU Count": psutil.cpu_count(),
            "Total RAM": math.ceil(psutil.virtual_memory().total / (1024 * 1024 * 1024)),
            "Python Version": platform.python_version()
        }
        if cpool_url != lpool_url:
            node_dict.update({
                "Cluster Database": cpool_url,
            })
        node_dict.update({
            "Database URL": lpool_url
        })
        # all services ports
        for service_class in ServiceRegistry.services().values():
            service = ServiceRegistry.get(service_class)
            if not service:
                continue
            for key, value in service.get_ports().items():
                node_dict[key] = repr(value)

        return node_dict

    @override
    async def get_config(self) -> dict:
        return self.read_locals()

    @override
    async def set_config(self, config: dict) -> dict:
        config_file = os.path.join(self.config_dir, 'nodes.yaml')

        def merge_config_into_document(document: Any) -> None:
            """Deep-merge the changes into THIS node's block; every other block is left as it is."""
            node_block = document.get(self.name)
            if node_block is None:
                raise ConfigWriteError(
                    f"nodes.yaml has no block for node '{self.name}'.")
            document[self.name] = utils.deep_merge(node_block, config)

        # No schema check: the node schema validates the WHOLE document, so a fault in another node's
        # block would refuse this edit.
        configwrite.patch_config_file(config_file, merge_config_into_document, schemas=None)
        return self.read_locals()
