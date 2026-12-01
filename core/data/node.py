from __future__ import annotations

import aiohttp
import logging
import os

from abc import ABC, abstractmethod
from core import utils
from core.translations import get_translation
from core.utils.db_setup import rebuild_url
from core.utils.helper import YAMLError
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse, unquote

from core.utils.yaml_helper import new_yaml
from ruamel.yaml.error import MarkedYAMLError

if TYPE_CHECKING:
    from core import Server, Instance

__all__ = [
    "Node",
    "UploadStatus",
    "SortOrder",
    "InstallationException",
    "FatalException",
    "UPDATE_STOOD_BY",
    "UPDATE_SERVERS_UP"
]


_ = get_translation('core')

#: :meth:`Node.dcs_update` return codes for "the installer was never started". They are negative because no
#: updater exit code is, so a real updater result can never be mistaken for one of them.
#:
#: the shared installation is being updated by another cluster, which powered its servers off; this node stood by.
UPDATE_STOOD_BY = -2
#: servers were still running on the shared installation when the window opened, so the installer was refused.
UPDATE_SERVERS_UP = -3


class UploadStatus(Enum):
    OK = auto()
    FILE_EXISTS = auto()
    FILE_IN_USE = auto()
    READ_ERROR = auto()
    WRITE_ERROR = auto()
    #: Refused before anything was written: the server is in a state that owns the mission list.
    BUSY = auto()


class SortOrder(Enum):
    NAME = auto()
    DATE = auto()


class FatalException(Exception):
    def __init__(self, message: str | None = None):
        super().__init__(message)


class InstallationException(FatalException):
    def __init__(self, message: str | None = None):
        super().__init__(message)


class Node(ABC):

    def __init__(self, name: str, config_dir: str = 'config', restarted: bool = False):
        self.name = name
        self.log = logging.getLogger(f"{self.__class__.__module__}.{self.__class__.__name__}")
        self.config_dir : str = config_dir
        self.instances: dict[str, Instance] = {}
        self.locals = None
        self.config = self.read_config(os.path.join(config_dir, 'main.yaml'))
        # (temporarily) disable validation on restarts (due to updates)
        if restarted:
            self.config['validation'] = 'none'
        self.guild_id: int = int(self.config['guild_id'])
        self.dcs_version = None
        self.slow_system: bool = False
        self.is_remote: bool = False

    def __repr__(self):
        return self.name

    @property
    @abstractmethod
    def master(self) -> bool:
        raise NotImplementedError()

    @master.setter
    @abstractmethod
    def master(self, value: bool):
        raise NotImplementedError()

    @property
    @abstractmethod
    def claimed_master(self) -> bool:
        raise NotImplementedError()

    @property
    @abstractmethod
    def public_ip(self) -> str:
        raise NotImplementedError()

    @property
    @abstractmethod
    def installation(self) -> str | None:
        raise NotImplementedError()

    @property
    def _proxy_config(self) -> dict:
        """This node's proxy settings: the node's own block in ``nodes.yaml``, else the bot service's ``bot.yaml``.

        A bare URL string is read as ``{"url": …}``. A missing ``bot.yaml`` means "no proxy": that file only
        exists where the bot service runs.
        """
        if 'proxy' not in self.locals:
            try:
                config = new_yaml().load(
                    Path(os.path.join(self.config_dir, 'services', 'bot.yaml')).read_text(encoding='utf-8'))
            except FileNotFoundError:
                config = {}
            self.locals['proxy'] = config.get('proxy') or {}
        proxy = self.locals['proxy']
        if isinstance(proxy, str):
            proxy = self.locals['proxy'] = {'url': proxy}
        return proxy or {}

    @property
    def proxy(self) -> str | None:
        url = self._proxy_config.get('url')
        return str(url) if url else None

    @property
    def proxy_auth(self) -> aiohttp.BasicAuth | None:
        if 'proxy_auth' not in self.locals:
            proxy = self._proxy_config
            username = proxy.get('username')
            password = proxy.get('password') or None
            if not password:
                try:
                    password = utils.get_password('proxy', self.config_dir)
                except ValueError:
                    password = None
            self.locals['proxy_auth'] = (
                aiohttp.BasicAuth(username, password) if username and password else None)
        return self.locals['proxy_auth']

    @property
    def extensions(self) -> dict:
        return self.locals.get('extensions', {})

    def read_config(self, file: str) -> dict:
        try:
            # we need to read first, otherwise we would not know the validation settings
            config = new_yaml().load(Path(file).read_text(encoding='utf-8'))
            validation = config.get('validation', 'lazy')
            if validation in ['strict', 'lazy']:
                utils.validate(file, ['schemas/main_schema.yaml'], raise_exception=(validation == 'strict'))

            # check if we need to secure the database URL
            database_url = config.get('database', {}).get('url')
            if database_url:
                url = urlparse(database_url)
                if url.password != 'SECRET':
                    utils.set_password('clusterdb', unquote(url.password), self.config_dir)
                    port = url.port or 5432
                    config['database']['url'] = rebuild_url(
                        url, host=url.hostname, port=port, password='SECRET')
                    with open(file, 'w', encoding='utf-8') as f:
                        new_yaml().dump(config, f)
                    self.log.info("Database password found, removing it from config.")

            # set defaults
            config['autoupdate'] = config.get('autoupdate', False)
            config['logging'] = config.get('logging', {})
            config['logging']['loglevel'] = config['logging'].get('loglevel', 'DEBUG')
            config['logging']['logrotate_size'] = config['logging'].get('logrotate_size', 10485760)
            config['logging']['logrotate_count'] = config['logging'].get('logrotate_count', 5)
            config['logging']['utc'] = config['logging'].get('utc', True)
            config['chat_command_prefix'] = config.get('chat_command_prefix', '-')
            return config
        except FileNotFoundError:
            raise InstallationException("No main.yaml found.")
        except MarkedYAMLError as ex:
            raise YAMLError(file, ex)

    @abstractmethod
    def read_locals(self) -> dict:
        raise NotImplementedError()

    @abstractmethod
    async def shutdown(self, rc: int = -2):
        raise NotImplementedError()

    @abstractmethod
    async def restart(self):
        raise NotImplementedError()

    @abstractmethod
    async def upgrade_pending(self) -> bool:
        raise NotImplementedError()

    @abstractmethod
    async def upgrade_is_major(self) -> bool:
        raise NotImplementedError()

    @abstractmethod
    async def upgrade(self):
        raise NotImplementedError()

    @abstractmethod
    async def dcs_update(self, branch: str | None = None, version: str | None = None,
                         warn_times: list[int] = None, announce: bool | None = True,
                         actor: str | None = None):
        """Update DCS World on this node and return the updater's exit code.

        ``0`` means the installer ran and reported success. An installation that is shared between clusters is
        updated under a window, and the installer is NOT started when the window could not be taken
        (:data:`UPDATE_STOOD_BY`) or when servers were still running on it (:data:`UPDATE_SERVERS_UP`) — a caller
        that reads those as success announces an update that never happened.

        :param actor: the display name of the person who triggered the update, when a person did. It is carried into
            the start and end rows of the update's audit; a timer, a cron action or the website leave it ``None``.
        """
        raise NotImplementedError()

    @abstractmethod
    async def is_dcs_update_available(self) -> str | None:
        """The newer version string when the installed DCS branch has one, otherwise ``None``.

        An unreachable or failing ED endpoint is answered with ``None``, never an exception: the caller
        reports "no update" rather than propagating a publisher outage.
        """
        raise NotImplementedError()

    @abstractmethod
    async def dcs_update_in_progress(self) -> bool:
        """Whether a DCS update is running on this node RIGHT NOW.

        True from before an update takes its window until after the servers it stepped down are restored, so a
        caller can tell "an update owns this installation" from ``update_pending`` (the update BODY) and
        ``installer_running`` (the subprocess). False on a node that never updated or has finished updating.
        """
        raise NotImplementedError()

    @abstractmethod
    async def dcs_repair(self, warn_times: list[int] = None, slow: bool | None = False,
                         check_extra_files: bool | None = False):
        raise NotImplementedError()

    @abstractmethod
    async def get_dcs_branch_and_version(self) -> tuple[str, str]:
        raise NotImplementedError()

    @abstractmethod
    async def handle_module(self, what: str, module: str) -> int:
        raise NotImplementedError()

    @abstractmethod
    async def get_installed_modules(self) -> list[str]:
        raise NotImplementedError()

    @abstractmethod
    async def get_available_modules(self) -> list[str]:
        raise NotImplementedError()

    @abstractmethod
    async def get_available_dcs_versions(self, branch: str) -> list[str] | None:
        raise NotImplementedError()

    @abstractmethod
    async def get_latest_version(self, branch: str) -> str | None:
        raise NotImplementedError()

    @abstractmethod
    async def shell_command(self, cmd: str, timeout: int = 60) -> tuple[str, str] | None:
        raise NotImplementedError()

    @abstractmethod
    async def read_file(self, path: str) -> bytes | int:
        raise NotImplementedError()

    @abstractmethod
    async def read_file_window(self, path: str, *, length: int, offset: int | None = None,
                               behind: int | None = None) -> tuple[bytes, int, int | float] | tuple[int, int, int | float]:
        """A WINDOW of a file — never the whole file — plus its size and IDENTITY at read time.

        A read-only, WINDOWED sibling of :meth:`read_file`, for files too large to move whole (a
        running server's ``dcs.log``). Exactly one of ``offset`` / ``behind`` names the window:

        * ``offset`` — the bytes AT ``offset``, up to ``length`` of them; the way a FOLLOWER
          continues from where it last stopped;
        * ``behind`` — the bytes ENDING just before ``behind``, up to ``length`` of them; the way a
          reader PAGES BACK through a file it cannot move whole.

        It returns ``(window, size, identity)``:

        * ``size`` — the file's size AT READ TIME: the reader needs it to notice a truncated/rotated
          file (``size < offset`` means a NEW log) and to page correctly;
        * ``identity`` — a value that does NOT change when the file is APPENDED to but DOES change
          when it is REPLACED (``st_ctime`` where that is a creation time, e.g. Windows; the inode on
          POSIX, where ``st_ctime`` is an inode-change time). It is what lets a follower see a
          rotation even when the replacement file is ALREADY BIGGER than the offset it holds.

        An ``offset`` at or past the end yields an EMPTY window; a window longer than the file yields
        the file; ``length`` is CLAMPED to the primitive's own ceiling (``NODE_READ_WINDOW_MAX_BYTES``
        in ``nodeimpl``), so the window can never become a whole-file transfer. A missing file raises
        ``FileNotFoundError`` and an unreadable one ``PermissionError`` — the same failures the
        whole-file read already has, and no new ones.

        The whole-file :meth:`read_file`, its callers and the mission transfer path are UNTOUCHED: a
        caller that does not ask for a window gets exactly today's behaviour.
        """
        raise NotImplementedError()

    @abstractmethod
    async def write_file(self, target: str, source: str | int, overwrite: bool = False) -> UploadStatus:
        raise NotImplementedError()

    @abstractmethod
    async def list_directory(self, path: str, *, pattern: str | list[str] = '*',
                             order: SortOrder = SortOrder.DATE,
                             is_dir: bool = False, ignore: list[str] = None, traverse: bool = False
                             ) -> tuple[str, list[str]]:
        raise NotImplementedError()

    @abstractmethod
    async def list_files(self, path: str, *, pattern: str | list[str] = '*'
                         ) -> list[tuple[str, int, float]]:
        """The FILES matching *pattern* in *path*, each as ``(path, size, mtime)``, NEWEST FIRST.

        A read-only sibling of :meth:`list_directory`, adding the two facts a download list needs and
        ``list_directory`` does not carry: each file's SIZE in bytes and its MODIFICATION TIME (a Unix
        epoch second). The result is ordered by ``mtime`` DESCENDING — the newest file first — so an
        operator choosing between several logs sees which one is which without a second call.

        The paths are ABSOLUTE, resolved on the node that answers (exactly as :meth:`list_directory`
        does), so a caller never builds a path from request data: it enumerates, and selects an entry
        by the identity the enumeration itself produced. A directory that does not exist yields the
        empty list (there are simply no files), never an error.
        """
        raise NotImplementedError()

    @abstractmethod
    async def disk_space(self, path: str) -> tuple[int, int]:
        """``(total, free)`` in bytes of the FILESYSTEM holding *path*, measured on the owning node.

        The measurement runs where the disk is: a node keeps its missions, its music and its logs in
        directories that may sit on different drives, so this is the only authority on how much room
        a write into *path* has. A path that does not exist yet is measured on its nearest existing
        ancestor — the drive the write would land on — because a destination directory comes into
        being with the first file written into it.

        Read-only and never raising: ``(0, 0)`` is the answer when nothing can be measured (a path
        with no existing ancestor, a drive that is not mounted), so a caller renders "unknown"
        instead of failing.
        """
        raise NotImplementedError()

    @abstractmethod
    async def disk_usage(self) -> list[dict]:
        """Every FIXED drive of the node, each as ``{"drive", "total", "free"}``, TIGHTEST FIRST.

        The read-only sibling of :meth:`disk_space`, which measures the ONE filesystem holding a
        path: this enumerates the drives a node HAS, so a console can state the room left on each of
        them without knowing a path on any. Figures are bytes, measured on the node itself.

        ``drive`` is the short label a person reads — ``"D:"`` on Windows, the mount point (``"/"``,
        ``"/mnt/data"``) elsewhere. Left out, deliberately: a mount of zero size, a REMOVABLE medium
        (a USB stick, a CD-ROM) and a NETWORK share — none of them is room a node's own files can
        live on, and listing one would offer space that is not there. A mount that cannot be
        measured is skipped too, never reported as a zero.

        The order is by FREE FRACTION ascending: the tightest drive is the first entry, so a caller
        that draws only the head of the list draws the one that will run out first. An empty list is
        the honest answer for a node with nothing measurable, never an error.
        """
        raise NotImplementedError()

    @abstractmethod
    async def create_directory(self, path: str):
        raise NotImplementedError()

    @abstractmethod
    async def remove_file(self, path: str):
        raise NotImplementedError()

    @abstractmethod
    async def rename_file(self, old_name: str, new_name: str, *, force: bool | None = False):
        raise NotImplementedError()

    @abstractmethod
    async def rename_server(self, server: Server, new_name: str):
        raise NotImplementedError()

    @abstractmethod
    async def add_instance(self, name: str, *, template: str = "") -> Instance:
        raise NotImplementedError()

    @abstractmethod
    async def delete_instance(self, instance: Instance, remove_files: bool) -> None:
        raise NotImplementedError()

    @abstractmethod
    async def rename_instance(self, instance: Instance, new_name: str) -> None:
        raise NotImplementedError()

    @abstractmethod
    async def find_all_instances(self) -> dict[str, str]:
        raise NotImplementedError()

    @abstractmethod
    async def migrate_server(self, server: Server, instance: Instance) -> None:
        raise NotImplementedError()

    @abstractmethod
    async def bind_server(self, instance_name: str, name: str, channels: dict | None = None) -> None:
        raise NotImplementedError()

    @abstractmethod
    async def unregister_server(self, server: Server) -> None:
        raise NotImplementedError()

    @abstractmethod
    async def install_plugin(self, plugin: str) -> bool:
        raise NotImplementedError()

    @abstractmethod
    async def uninstall_plugin(self, plugin: str) -> bool:
        raise NotImplementedError()

    @abstractmethod
    async def get_cpu_info(self, used: bool = True, export: bool = False) -> bytes | dict | int:
        raise NotImplementedError()

    @abstractmethod
    async def info(self) -> dict:
        raise NotImplementedError()

    @abstractmethod
    async def get_config(self) -> dict:
        raise NotImplementedError()

    @abstractmethod
    async def set_config(self, config: dict) -> dict:
        raise NotImplementedError()

    @abstractmethod
    async def is_alive(self, timeout: int = 30) -> bool:
        raise NotImplementedError()
