from __future__ import annotations

import aiofiles
import asyncio
import discord.errors
import inspect
import json
import logging
import os
import psycopg
import re
import shutil
import sqlparse
import sys
import time

from abc import ABC, ABCMeta
from copy import deepcopy
from core import utils
from core.services.registry import ServiceRegistry
from discord import app_commands, Interaction
from discord.app_commands import locale_str
from discord.app_commands.commands import CommandCallback, GroupT, P, T
from discord.ext import commands
from discord.utils import MISSING, _shorten
from packaging.version import parse, Version
from pathlib import Path
from typing import Type, TYPE_CHECKING, Any, Callable, Generic, LiteralString, cast

from .const import DEFAULT_TAG
from .listener import TEventListener
from .utils.helper import YAMLError

from core.utils.yaml_helper import new_yaml
from ruamel.yaml.error import MarkedYAMLError

if TYPE_CHECKING:
    from core import Server
    from services.bot import DCSServerBot

BACKUP_FOLDER = 'config/backup/{}'

#: Seconds a schema statement may wait for a lock before the migration fails and names the holder.
MIGRATION_LOCK_TIMEOUT_S = 10

#: Maximum hops a plugin schema migration walk may take; a longer chain stops with an ERROR.
MAX_MIGRATION_HOPS = 1000


def _schema_previous_top(plugin_name: str, target: str, log: logging.Logger) -> Version | None:
    """The validated ``SCHEMA_PREVIOUS_TOP`` of *plugin_name*, or None when absent or unusable.

    Called only when the walk crosses a major version. The declaration is read from
    ``sys.modules['plugins.<plugin_name>']``; a plugin module that is not loaded logs one WARNING
    naming the plugin, the declaration cannot be read. A declaration that does not parse, is not
    one major below the target major, or is not below the target logs one WARNING naming the
    plugin, the raw value and the reason, and is ignored.
    """
    module = sys.modules.get('plugins.' + plugin_name)
    if module is None:
        log.warning(f'Plugin "{plugin_name}": module plugins.{plugin_name} is not loaded, so '
                    f'SCHEMA_PREVIOUS_TOP cannot be read.')
        return None
    raw = getattr(module, 'SCHEMA_PREVIOUS_TOP', None)
    if raw is None:
        return None
    tm = parse(target)
    try:
        top = parse(raw)
    except Exception:
        log.warning(f'Plugin "{plugin_name}": ignoring SCHEMA_PREVIOUS_TOP {raw!r}: '
                    f'it does not parse as a version.')
        return None
    if top.major != tm.major - 1:
        log.warning(f'Plugin "{plugin_name}": ignoring SCHEMA_PREVIOUS_TOP {raw!r}: its major '
                    f'{top.major} is not one major below the target major {tm.major}.')
        return None
    if top >= tm:
        log.warning(f'Plugin "{plugin_name}": ignoring SCHEMA_PREVIOUS_TOP {raw!r}: it is not '
                    f'below the target version {target}.')
        return None
    return top


#: An old-major SQL migration file: update_v<major>.<minor>.sql.
_UPDATE_SQL = re.compile(r'^update_v(\d+)\.(\d+)\.sql$')


def _sql_hop_top(plugin_name: str, installed: Version) -> Version | None:
    """The implicit old-major hop target derived from shipped ``update_v<major>.<minor>.sql`` files.

    Returns ``<installed.major>.<highest minor + 1>`` over the files whose hop target minor is
    greater than the installed minor, or None when the installed major has no such file.
    """
    db_dir = Path(f'./plugins/{plugin_name}/db')
    if not db_dir.is_dir():
        return None
    highest: int | None = None
    for entry in db_dir.iterdir():
        match = _UPDATE_SQL.match(entry.name)
        if match is None:
            continue
        major, minor = int(match.group(1)), int(match.group(2))
        if major != installed.major or minor + 1 <= installed.minor:
            continue
        if highest is None or minor > highest:
            highest = minor
    if highest is None:
        return None
    return parse(f'{installed.major}.{highest + 1}')


def _next_schema_version(installed: str, target: str, previous_top: Version | None) -> str:
    """The next hop of a schema migration walk from *installed* towards *target*."""
    im = parse(installed)
    tm = parse(target)
    # a 2.x install collapses to the 3.0 baseline, it was never an incremental 3.x chain
    if im.major == 2 and tm.major >= 3:
        return '3.0'
    if im.major < tm.major:
        if previous_top is not None and previous_top.major == im.major and im < previous_top:
            return f'{im.major}.{im.minor + 1}'
        return f'{tm.major}.0'
    return f'{im.major}.{im.minor + 1}'

#: Waiting sessions plus the granted locks that conflict with them, read in one statement.
_LOCK_HOLDERS_SQL = """
SELECT a.pid, a.usename, a.state, a.wait_event_type, a.wait_event, l.relation::regclass
  FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
 WHERE NOT l.granted
 UNION ALL
SELECT a.pid, a.usename, a.state, a.wait_event_type, a.wait_event, l.relation::regclass
  FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
 WHERE l.granted AND l.relation IN (
           SELECT relation FROM pg_locks WHERE NOT granted AND relation IS NOT NULL)
"""

#: What pg_locks alone shows a role that cannot read pg_stat_activity.
_LOCK_HOLDERS_MINIMAL_SQL = """
SELECT pid, relation::regclass FROM pg_locks WHERE NOT granted
"""

__all__ = [
    "BACKUP_FOLDER",
    "command",
    "Command",
    "declared_version",
    "Group",
    "Plugin",
    "PluginError",
    "PluginConflictError",
    "PluginRequiredError",
    "PluginConfigurationError",
    "PluginInstallationError"
]


#: The ``__version__`` assignment of a plugin's ``version.py``, the plain file, not the module.
_VERSION_LINE = re.compile(r"""^__version__\s*=\s*['"]([^'"]+)['"]""", re.MULTILINE)

#: Declared version per plugin name. A miss is not cached: a plugin that appears is then found.
_declared_versions: dict[str, str] = {}


def declared_version(name: str) -> str | None:
    """The version ``plugins/<name>/version.py`` declares, or ``None`` for an unknown plugin.

    Read from the FILE rather than from ``sys.modules['plugins.<name>']``: services start before the
    plugins are imported, so the module does not exist yet when a service asks what its plugin
    declares. One regex per name, then cached.
    """
    cached = _declared_versions.get(name)
    if cached is not None:
        return cached
    path = Path(__file__).resolve().parents[1] / 'plugins' / name / 'version.py'
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return None
    match = _VERSION_LINE.search(text)
    if match is None:
        return None
    _declared_versions[name] = match.group(1)
    return match.group(1)


def command(
    *,
    name: str | locale_str = MISSING,
    description: str | locale_str = MISSING,
    nsfw: bool = False,
    auto_locale_strings: bool = True,
    extras: dict[Any, Any] = MISSING,
) -> Callable[[CommandCallback[GroupT, P, T]], Command[GroupT, P, T]]:
    """Creates an application command from a regular function.

    Parameters
    ------------
    name: :class:`str`
        The name of the application command. If not given, it defaults to a lower-case
        version of the callback name.
    description: :class:`str`
        The description of the application command. This shows up in the UI to describe
        the application command. If not given, it defaults to the first line of the docstring
        of the callback shortened to 100 characters.
    nsfw: :class:`bool`
        Whether the command is NSFW and should only work in NSFW channels. Defaults to ``False``.

        Due to a Discord limitation, this does not work on subcommands.
    auto_locale_strings: :class:`bool`
        If this is set to ``True``, then all translatable strings will implicitly
        be wrapped into :class:`locale_str` rather than :class:`str`. This could
        avoid some repetition and be more ergonomic for certain defaults such
        as default command names, command descriptions, and parameter names.
        Defaults to ``True``.
    extras: :class:`dict`
        A dictionary that can be used to store extraneous data.
        The library will not touch any values or keys within this dictionary.
    """

    def decorator(func: CommandCallback[GroupT, P, T]) -> Command[GroupT, P, T]:
        if not inspect.iscoroutinefunction(func):
            raise TypeError('command function must be a coroutine function')

        if description is MISSING:
            if func.__doc__ is None:
                desc = '…'
            else:
                desc = _shorten(func.__doc__)
        else:
            desc = description

        return Command(
            name=name if name is not MISSING else func.__name__,
            description=desc,
            callback=func,
            parent=None,
            nsfw=nsfw,
            auto_locale_strings=auto_locale_strings,
            extras=extras,
        )

    return decorator


class Command(app_commands.Command[GroupT, P, T]):

    def __init__(
        self,
        *,
        name: str | locale_str,
        description: str | locale_str,
        callback: CommandCallback[GroupT, P, T],
        nsfw: bool = False,
        parent: Group | None = None,
        guild_ids: list[int] | None = None,
        auto_locale_strings: bool = True,
        extras: dict[Any, Any] = MISSING,
    ):
        from services.bot import BotService

        super().__init__(name=name, description=description, callback=callback, nsfw=nsfw, parent=parent,
                         guild_ids=guild_ids, auto_locale_strings=auto_locale_strings, extras=extras)
        self.mention = ""
        self._bound = False
        # The trimming below needs a live bot. A plugin's commands module is imported
        # (and its @command decorators run) both at bot start and, with no bot involved,
        # whenever someone merely imports it — tests, tooling, a REPL. Only bind when a
        # bot is actually there; DCSServerBot._bind_commands() finishes the job for
        # anything built before it was.
        service = ServiceRegistry.get(BotService)
        if service is not None:
            self.bind(service.bot)

    def bind(self, bot) -> None:
        """Apply the cluster-dependent parameter trimming. Idempotent."""
        if self._bound:
            return
        self._bound = True
        # remove node parameter from slash commands if only one node is there
        nodes = len(bot.node.all_nodes)
        if 'node' in self._params and nodes == 1:
            del self._params['node']
        # remove server parameter from slash commands if only one server is there
        num_servers = len(bot.servers)
        if ('server' in self._params and
                ((num_servers <= 1 and nodes == 1) or not bot.locals.get('channels', {}).get('admin'))):
            del self._params['server']

    async def _do_call(self, interaction: Interaction, params: dict[str, Any]) -> T:
        if 'node' in inspect.signature(self._callback).parameters and 'node' not in params:
            params['node'] = interaction.client.node
        if 'server' in inspect.signature(self._callback).parameters and 'server' not in params:
            server = interaction.client.get_server(interaction)
            if not server:
                if len(interaction.client.servers) > 0:
                    try:
                        # noinspection PyUnresolvedReferences
                        await interaction.response.send_message(
                            'No server registered for this channel. '
                            'If the channel is correct, please try again in a bit, when the server has registered.',
                            ephemeral=True)
                        return None
                    except discord.errors.NotFound:
                        pass
                else:
                    # noinspection PyUnresolvedReferences
                    await interaction.response.send_message('No servers registered yet.', ephemeral=True)
                    return None
            params['server'] = server
        return await super()._do_call(interaction=interaction, params=params)


class Group(app_commands.Group):

    def command(
        self,
        *,
        name: str | locale_str = MISSING,
        description: str | locale_str = MISSING,
        nsfw: bool = False,
        auto_locale_strings: bool = True,
        extras: dict[Any, Any] = MISSING,
    ) -> Callable[[CommandCallback[GroupT, P, T]], Command[GroupT, P, T]]:
        """A decorator that creates an application command from a regular function under this group.

        Parameters
        ------------
        name: str | :class:`locale_str`
            The name of the application command. If not given, it defaults to a lower-case
            version of the callback name.
        description: str | :class:`locale_str`
            The description of the application command. This shows up in the UI to describe
            the application command. If not given, it defaults to the first line of the docstring
            of the callback shortened to 100 characters.
        nsfw: :class:`bool`
            Whether the command is NSFW and should only work in NSFW channels. Defaults to ``False``.
        auto_locale_strings: :class:`bool`
            If this is set to ``True``, then all translatable strings will implicitly
            be wrapped into :class:`locale_str` rather than :class:`str`. This could
            avoid some repetition and be more ergonomic for certain defaults such
            as default command names, command descriptions, and parameter names.
            Defaults to ``True``.
        extras: :class:`dict`
            A dictionary that can be used to store extraneous data.
            The library will not touch any values or keys within this dictionary.
        """

        def decorator(func: CommandCallback[GroupT, P, T]) -> Command[GroupT, P, T]:
            if not inspect.iscoroutinefunction(func):
                raise TypeError('command function must be a coroutine function')

            if description is MISSING:
                if func.__doc__ is None:
                    desc = '…'
                else:
                    desc = _shorten(func.__doc__)
            else:
                desc = description

            command = Command(
                name=name if name is not MISSING else func.__name__,
                description=desc,
                callback=func,
                nsfw=nsfw,
                parent=self,
                auto_locale_strings=auto_locale_strings,
                extras=extras,
            )
            self.add_command(command)
            return command

        return decorator


class PluginMeta(type(commands.Cog), ABCMeta):
    """Metaclass that satisfies both CogMeta and ABCMeta."""
    pass


class Plugin(commands.Cog, Generic[TEventListener], metaclass=PluginMeta):

    def __init__(self, bot: DCSServerBot, eventlistener: Type[TEventListener] = None, name: str | None = None):
        super().__init__()
        self.plugin_name = name or type(self).__module__.split('.')[-2]
        self.plugin_version = getattr(sys.modules['plugins.' + self.plugin_name], '__version__')
        self.bot: DCSServerBot = bot
        self.node = bot.node
        self.bus = None
        self.log = logging.getLogger(f"{self.__class__.__module__}.{self.__class__.__name__}")
        self.pool = self.bot.pool
        self.apool = self.bot.apool
        self.loop = self.bot.loop
        self.locals = self.read_locals()
        if self.plugin_name != 'commands' and 'commands' in self.locals:
            self.change_commands(self.locals['commands'], {x.name: x for x in self.get_app_commands()})
        self._config = dict[str, dict]()
        self.eventlistener: TEventListener = eventlistener(self) if eventlistener else None

    async def cog_load(self) -> None:
        from services.servicebus import ServiceBus

        await self.install()
        self.bus = ServiceRegistry.get(ServiceBus)
        if self.eventlistener:
            self.bus.register_eventListener(self.eventlistener)
        self.log.info(f'  => {self.__cog_name__} loaded.')

    async def cog_unload(self) -> None:
        if self.eventlistener:
            await self.eventlistener.shutdown()
            self.bus.unregister_eventListener(self.eventlistener)
        # delete a possible configuration
        self._config.clear()
        self.log.info(f'  => {self.__cog_name__} unloaded.')

    def change_commands(self, cmds: dict, all_cmds: dict) -> None:
        for name, params in cmds.items():
            for cmd_name, cmd in all_cmds.items():
                if cmd_name == name and isinstance(cmd, Group):
                    group_commands = {x.name: x for x in cmd.commands}
                    if isinstance(params, list):
                        for param in params:
                            self.change_commands(param, group_commands)
                    elif isinstance(params, dict):
                        self.change_commands(params, group_commands)
                    else:
                        self.log.warning(f"{self.__cog_name__} command {name} has no params!")
                    break
                elif cmd_name == name and isinstance(cmd, Command):
                    if not params:
                        self.log.warning(
                            f"{self.__cog_name__}: Command overwrite of /{cmd.qualified_name} with no parameters!")
                        break
                    if cmd.parent:
                        cmd.parent.remove_command(cmd.name)
                    if not params.get('enabled', True):
                        if not cmd.parent:
                            self.__cog_app_commands__.remove(cmd)
                        break
                    if 'name' in params:
                        cmd.name = params['name']
                    if 'description' in params:
                        cmd.description = params['description']
                    if 'roles' in params:
                        for idx, check in enumerate(cmd.checks.copy()):
                            if 'has_role' in check.__qualname__:
                                cmd.remove_check(check)
                        if len(params['roles']):
                            # noinspection PyUnresolvedReferences
                            cmd.add_check(utils.cmd_has_roles(params['roles'].copy()).predicate)
                    if cmd.parent:
                        cmd.parent.add_command(cmd)
                    break
            else:
                self.log.warning(
                    f"Command/group \"/{name}\" not found in plugin \"{self.__cog_name__}\", can't overwrite it!")

    async def install(self) -> bool:
        if await self._init_db():
            # create report directories for convenience
            source_path = f'./plugins/{self.plugin_name}/reports'
            if os.path.exists(source_path):
                target_path = f'./reports/{self.plugin_name}'
                if not os.path.exists(target_path):
                    os.makedirs(target_path)
            return True
        return False

    async def migrate(self, new_version: str, conn: psycopg.AsyncConnection | None = None) -> None:
        pass

    async def before_dcs_update(self) -> None:
        pass

    async def after_dcs_update(self) -> None:
        pass

    async def prune(self, conn: psycopg.AsyncConnection, days: int) -> None:
        pass

    #: Tables this plugin's prune() deletes rows from; analyze_relations() runs over them.
    PRUNE_RELATIONS: tuple[str, ...] = ()

    #: Relations whose ANALYZE already failed, so each warns once per plugin instance.
    _analyzed_warned: set[str]

    async def analyze_relations(self, conn: psycopg.AsyncConnection, *relations: str) -> None:
        """``ANALYZE`` each relation, one statement per relation in its own savepoint.

        A relation that raises is warned once per relation per plugin instance and skipped: the
        remaining relations are still analysed and the connection stays usable for the next
        statement. One DEBUG line per non-empty pass names each analysed relation and its
        milliseconds. An empty *relations* issues no statement and logs nothing.
        """
        warned = getattr(self, '_analyzed_warned', None)
        if warned is None:
            warned = self._analyzed_warned = set()
        analysed: list[str] = []
        for relation in relations:
            started = time.monotonic()
            try:
                async with conn.transaction():
                    await conn.execute(cast(LiteralString, f"ANALYZE {relation};"))
            except psycopg.Error as ex:
                if relation not in warned:
                    warned.add(relation)
                    self.log.warning(
                        "ANALYZE failed on %s (%s). The statement was rolled back to its savepoint, "
                        "the remaining relations are still analysed and the connection stays usable. "
                        "This warning is logged once per relation per plugin instance.", relation, ex)
                continue
            analysed.append(f"{relation} {round((time.monotonic() - started) * 1000)} ms")
        if analysed:
            self.log.debug("Analysed %d relations (%s)", len(analysed), ", ".join(analysed))

    async def _lock_holders(self, conn: psycopg.AsyncConnection) -> list[str]:
        """The sessions blocking the migration as ``pid/user/state/relation`` lines, best effort.

        The failed transaction is rolled back first: no statement runs in an aborted transaction. A
        role that cannot read ``pg_stat_activity`` falls back to the pid and relation ``pg_locks``
        alone reports. Nothing here raises — a broken diagnostic must never hide the migration error
        it annotates. At most two lines are returned.
        """
        try:
            await conn.rollback()
        except Exception:
            pass
        for statement in (_LOCK_HOLDERS_SQL, _LOCK_HOLDERS_MINIMAL_SQL):
            try:
                cursor = await conn.execute(statement)
                rows = await cursor.fetchall()
            except Exception:
                continue
            holders: list[str] = []
            for row in rows:
                if len(row) >= 6:
                    pid, user, state = row[0], row[1], row[2]
                    relation = row[5]
                    holders.append(
                        f'pid {pid}, user {user}, state {state}, relation {relation}')
                else:
                    pid, relation = row[0], row[-1]
                    holders.append(f'pid {pid}, relation {relation}')
                if len(holders) == 2:
                    break
            return holders
        return []

    async def _migration_failed(self, conn: psycopg.AsyncConnection, path: str, statement: str) -> None:
        """Log the ERROR that a lock-timeout failure deserves, naming the statement and the holder."""
        first_line = ' '.join(statement.strip().splitlines()[0].split())
        message = (
            f'Migration of plugin "{self.plugin_name}" failed on {path}: the statement starting '
            f'"{first_line}" waited more than {MIGRATION_LOCK_TIMEOUT_S}s for a lock. '
            f'Another session holds a lock on a table that statement needs; the migration retries '
            f'on the next start, the version stays un-advanced until then.'
        )
        holders = await self._lock_holders(conn)
        if holders:
            message += ' Blocking now: ' + '; '.join(holders) + '.'
        else:
            message += ' No blocking session was readable from the server.'
        self.log.error(message)

    async def _apply_sql_file(self, conn: psycopg.AsyncConnection, execute, path: str, text: str) -> None:
        """Run every statement of *text* (the file at *path*) under a bounded lock wait.

        *execute* runs one SQL string — the connection or a cursor on it. ``SET LOCAL`` comes first,
        so every statement of the file inherits the timeout from the transaction. A ``lock_timeout``
        failure logs the plugin, the file, the statement and the holder, then re-raises: a file that
        did not complete must not record its version.
        """
        statements = [stmt.strip() for stmt in sqlparse.split(text, encoding='utf-8') if stmt.strip()]
        if not statements:
            return
        await execute(f"SET LOCAL lock_timeout = '{MIGRATION_LOCK_TIMEOUT_S}s'")
        for statement in statements:
            statement = statement.rstrip()
            self.log.debug(statement)
            try:
                await execute(statement)
            except psycopg.errors.LockNotAvailable:
                await self._migration_failed(conn, path, statement)
                raise

    async def _init_db(self) -> bool:
        async with self.apool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute('SELECT version FROM plugins WHERE plugin = %s', (self.plugin_name,))
                # first installation
                if cursor.rowcount == 0:
                    tables_file = f'./plugins/{self.plugin_name}/db/tables.sql'
                    if os.path.exists(tables_file):
                        async with aiofiles.open(tables_file, mode='r') as tables_sql:
                            await self._apply_sql_file(conn, cursor.execute, tables_file,
                                                       await tables_sql.read())
                    await cursor.execute("""
                        INSERT INTO plugins (plugin, version) VALUES (%s, %s) 
                        ON CONFLICT (plugin) DO NOTHING
                    """, (self.plugin_name, self.plugin_version))
                    self.log.info(f'  => {self.__cog_name__} installed.')
                    return True
                else:
                    installed = (await cursor.fetchone())[0]
                    # old variant, to be migrated
                    if installed.startswith('v'):
                        installed = installed[1:]
                    previous_top = None
                    if parse(installed).major < parse(self.plugin_version).major:
                        previous_top = _schema_previous_top(
                            self.plugin_name, self.plugin_version, self.log)
                    hops = 0
                    while parse(installed) < parse(self.plugin_version):
                        hops += 1
                        if hops > MAX_MIGRATION_HOPS:
                            self.log.error(
                                f'Migration of plugin "{self.plugin_name}" stopped after '
                                f'{MAX_MIGRATION_HOPS} hops at version {installed} towards '
                                f'{self.plugin_version}.')
                            return False
                        im = parse(installed)
                        tm = parse(self.plugin_version)
                        if im.major < tm.major:
                            if previous_top is not None and previous_top.major == im.major:
                                effective_top = previous_top
                            else:
                                effective_top = _sql_hop_top(self.plugin_name, im)
                        else:
                            effective_top = None
                        next_version = _next_schema_version(installed, self.plugin_version, effective_top)
                        if parse(next_version) <= parse(installed):
                            self.log.error(
                                f'Migration of plugin "{self.plugin_name}" stopped: the hop from '
                                f'{installed} to {next_version} does not advance the version.')
                            return False
                        updates_file = f'./plugins/{self.plugin_name}/db/update_v{installed}.sql'
                        if os.path.exists(updates_file):
                            async with aiofiles.open(updates_file, mode='r') as updates_sql:
                                await self._apply_sql_file(conn, conn.execute, updates_file,
                                                           await updates_sql.read())
                        await self.migrate(next_version, conn)
                        self.log.info(f'  => {self.__cog_name__} migrated to version {next_version}.')
                        await cursor.execute('UPDATE plugins SET version = %s WHERE plugin = %s',
                                             (next_version, self.plugin_name))
                        installed = next_version
                    return False

    @staticmethod
    def migrate_to_3(node: str, plugin_name: str):
        os.makedirs(BACKUP_FOLDER.format(node), exist_ok=True)
        old_file = f'config/{plugin_name}.json'
        new_file = f'config/plugins/{plugin_name}.yaml'
        with open(old_file, mode='r', encoding='utf-8') as infile:
            old = json.load(infile)
        if os.path.exists(new_file):
            all_new = new_yaml().load(Path(new_file).read_text(encoding='utf-8'))
            exists = True
        else:
            all_new = {}
            exists = False
        if 'configs' in old:
            new = all_new[node] = {}
            for config in old['configs']:
                if 'installation' in config:
                    instance = config['installation']
                    new[instance] = config
                    del new[instance]['installation']
                elif not exists:
                    # we only overwrite the default on the master
                    all_new[DEFAULT_TAG] = config
            if 'commands' in old:
                all_new['commands'] = old['commands']
            if not all_new[node]:
                del all_new[node]
        else:
            all_new = old
        with open(new_file, mode='w', encoding='utf-8') as outfile:
            new_yaml().dump(all_new, outfile)
        shutil.move(old_file, BACKUP_FOLDER)

    def read_locals(self) -> dict:
        old_file = os.path.join(self.node.config_dir, f'{self.plugin_name}.json')
        new_file = os.path.join(self.node.config_dir, 'plugins', f'{self.plugin_name}.yaml')
        if os.path.exists(old_file):
            self.log.info('  => Migrating old JSON config format to YAML ...')
            self.migrate_to_3(self.node.name, self.plugin_name)
            self.log.info(f'  => Config file {old_file} migrated to {new_file}.')
        if os.path.exists(new_file):
            filename = new_file
        elif os.path.exists(f'./plugins/{self.plugin_name}/config/config.yaml'):
            filename = f'./plugins/{self.plugin_name}/config/config.yaml'
        else:
            return {}
        self.log.debug(f'  => Reading plugin configuration from {filename} ...')
        try:
            validation = self.node.config.get('validation', 'lazy')
            path = f'./plugins/{self.plugin_name}/schemas'
            if os.path.exists(path) and validation in ['strict', 'lazy']:
                schema_files = [str(x) for x in Path(path).glob('*.yaml')]
                if schema_files:
                    schema_files.append('schemas/commands_schema.yaml')
                    utils.validate(filename, schema_files, raise_exception=(validation == 'strict'))
                else:
                    self.log.warning(f'  - No schema files found for plugin {self.plugin_name}.')

            return new_yaml().load(Path(filename).read_text(encoding='utf-8'))
        except MarkedYAMLError as ex:
            raise YAMLError(filename, ex)

    # get default and specific configs to be merged in derived implementations
    def get_base_config(self, server: Server) -> tuple[dict | None, dict | None]:
        def get_theatre() -> str | None:
            if server.current_mission:
                return server.current_mission.map
            else:
                return asyncio.run(server.get_current_mission_theatre())

        def get_mission() -> str | None:
            if server.current_mission:
                return server.current_mission.name
            else:
                return os.path.basename(asyncio.run(server.get_current_mission_file()))[:-4]

        def filter_element(element: dict) -> dict:
            full = deepcopy(element)
            if 'terrains' in element:
                theatre = get_theatre()
                if not theatre:
                    return full
                del full['terrains']
                for _theatre in element['terrains'].keys():
                    if theatre.casefold() == _theatre.casefold():
                        return full | element['terrains'][_theatre]
                return full
            elif 'missions' in element:
                mission = get_mission()
                if not mission:
                    return full
                del full['missions']
                for _mission in element['missions'].keys():
                    if mission.casefold() == _mission.casefold():
                        return full | element['missions'][_mission]
                return full
            else:
                return element

        default = deepcopy(filter_element(self.locals.get(DEFAULT_TAG) or {}))
        specific = deepcopy(filter_element(self.locals.get(server.node.name, self.locals).get(server.instance.name) or {}))
        return default, specific

    def get_config(self, server: Server | None = None, *, plugin_name: str | None = None,
                   use_cache: bool | None = True) -> dict:
        # retrieve the config from another plugin
        if plugin_name:
            for plugin in self.bot.cogs.values():  # type: Plugin
                if plugin.plugin_name == plugin_name:
                    return plugin.get_config(server, use_cache=use_cache)
            else:
                raise ValueError(f'Plugin "{plugin_name}" not found!')
        if not server:
            return self.locals.get(DEFAULT_TAG, {})
        if server.node.name not in self._config:
            self._config[server.node.name] = {}
        if server.instance.name not in self._config[server.node.name] or not use_cache:
            default, specific = self.get_base_config(server)
            self._config[server.node.name][server.instance.name] = utils.deep_merge(default, specific)
        return self._config[server.node.name][server.instance.name]

    async def update_ucid(self, conn: psycopg.AsyncConnection, old_ucid: str, new_ucid: str) -> None:
        # this function has to be implemented in your own plugin if the ucid of a user changed (steam <=> standalone)
        pass

    async def on_ready(self) -> None:
        pass


class PluginError(Exception, ABC):
    ...


class PluginRequiredError(PluginError):
    def __init__(self, plugin: str):
        super().__init__(f'Required plugin "{plugin.title()}" is missing!')


class PluginConflictError(PluginError):
    def __init__(self, plugin1: str, plugin2: str):
        super().__init__(f'Plugin "{plugin1.title()}" conflicts with plugin "{plugin2.title()}"!')


class PluginConfigurationError(PluginError):
    def __init__(self, plugin: str, option: str):
        super().__init__(f'Option "{option}" missing in {plugin}.yaml!')


class PluginInstallationError(PluginError):
    def __init__(self, plugin: str, reason: str):
        super().__init__(f'Plugin "{plugin.title()}" could not be installed: {reason}')
