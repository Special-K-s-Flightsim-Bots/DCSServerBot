import asyncio
import logging
import os
import time
import weakref
import discord
import sys

from collections import OrderedDict
from aiohttp import ClientError
from core import Channel, utils, Status, PluginError, Group, Node, DEFAULT_CHANNEL_PERMISSIONS, \
    SEND_ONLY_CHANNEL_PERMISSIONS, SEND_ONLY_WITH_EMBEDS_PERMISSIONS, Command
from core.data.node import FatalException
from core.listener import EventListener
from core.report.elements import PLOT_EXECUTOR, matplotlib_cache_dir, warm_plot_path
from core.services.registry import ServiceRegistry
from core.utils.audit import record_audit
from datetime import datetime, timezone
from discord import Thread, PrivilegedIntentsRequired
from discord.abc import PrivateChannel, GuildChannel
from discord.ext import commands, tasks
from typing import TYPE_CHECKING, Iterable, cast, Any

if TYPE_CHECKING:
    from core import Server, NodeImpl

__all__ = ["DCSServerBot", "IgnoreUnknownInteraction"]

#: How many ids ONE get_members call may resolve from the REST API; the rest stay unresolved.
MEMBER_FETCH_BUDGET = 50
#: Member fetches allowed to run at once, process-wide, shared by every get_member/get_members.
MEMBER_FETCH_CEILING = 5
#: How long a single REST fetch may take before that id is treated as unresolved.
MEMBER_FETCH_TIMEOUT = 5.0
#: How long a resolved member is reused without asking the REST API again.
MEMBER_CACHE_TTL = 300.0
#: How long a failed lookup is remembered, so a left user costs one REST call per window.
MEMBER_MISS_TTL = 300.0
#: Upper bound of the member cache; the oldest entry is evicted first.
MEMBER_CACHE_MAX = 2048
#: Minimum spacing of the truncation and timeout warnings.
MEMBER_FETCH_WARN_EVERY = 60.0

#: One fetch ceiling per running event loop: a semaphore may not be shared across loops.
_FETCH_SEMAPHORES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = \
    weakref.WeakKeyDictionary()
#: Monotonic timestamp of the last warning, per kind.
_LAST_WARNING: dict[str, float] = {}


def _fetch_semaphore() -> asyncio.Semaphore:
    """The process-wide fetch ceiling of the running loop, created on first use."""
    loop = asyncio.get_running_loop()
    semaphore = _FETCH_SEMAPHORES.get(loop)
    if semaphore is None:
        semaphore = _FETCH_SEMAPHORES[loop] = asyncio.Semaphore(MEMBER_FETCH_CEILING)
    return semaphore


def _warn_throttled(log: logging.Logger, kind: str, message: str) -> None:
    """Log *message* at most once per MEMBER_FETCH_WARN_EVERY for *kind*."""
    now = time.monotonic()
    if now - _LAST_WARNING.get(kind, 0.0) < MEMBER_FETCH_WARN_EVERY:
        return
    _LAST_WARNING[kind] = now
    log.warning(message)


def _caller_location() -> str:
    """``file:line`` of the first awaiting frame outside this module and the event loop."""
    frame = sys._getframe(1)
    while frame is not None:
        module = frame.f_globals.get('__name__', '')
        if module != __name__ and not module.startswith(('asyncio', 'concurrent')):
            return f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}"
        frame = frame.f_back
    return 'unknown'


class IgnoreUnknownInteraction(logging.Filter):
    """Drop the noisy 'Unknown interaction' (10062) errors that happen
    when an autocomplete callback finishes after the 3s interaction
    token has already expired. There is nothing we can do about them."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, discord.NotFound) and exc.code == 10062:
            return False  # suppress
        return True


class DCSServerBot(commands.Bot):

    def __init__(self, *args, **kwargs):
        from services.servicebus import ServiceBus

        super().__init__(*args, **kwargs)
        self.version: str = kwargs['version']
        self.sub_version: str = kwargs['sub_version']
        self.node: NodeImpl = kwargs['node']
        self.pool = self.node.pool
        self.apool = self.node.apool
        self.log = self.node.log
        self.locals = kwargs['locals']
        self.plugins = self.node.plugins
        self.bus: ServiceBus = cast(ServiceBus, ServiceRegistry.get(ServiceBus))
        self.eventListeners: set[EventListener] = self.bus.eventListeners
        self.audit_channel = None
        self.member: discord.Member | None = None
        self.synced: bool = False
        self._plot_warm_up: asyncio.Task | None = None
        self.tree.on_error = self.on_app_command_error
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._roles = None
        self._audit_cursor = None
        self._member_snapshots = {}
        self._member_cache: OrderedDict[int, tuple[discord.Member | None, float]] = OrderedDict()

    async def connect(self, *, reconnect: bool = True) -> None:
        try:
            if not self.intents.members:
                interval = max(15, self.locals.get('audit_log', {}).get('poll_interval', 30))
                self.audit_poll.change_interval(seconds=interval)
                self.audit_poll.start()
            await super().connect(reconnect=reconnect)
        except PrivilegedIntentsRequired:
            self.log.critical(
"""You do not have the `Server Members Intent` or the `Message Content Intent` enabled in your Discord Developer Portal.
If you have less than 10.000 users in your Discord server, please enable these Intents to get the most out of the bot.
If you have more than 10.000 player, you have to set `privileged_intents: false` in your config/services/bot.yaml."""
            )
            exit(-2)

    async def login(self, token: str) -> None:
        if not token:
            raise FatalException("No Discord token found! You need to configure it in the bot.yaml file.")
        await super().login(token)

    async def _announce_major_upgrade(self) -> None:
        """Tell the audit channel about an update the launcher deliberately did not apply.

        Scheduled, never awaited: ``setup_hook`` runs before the Discord connection is ready and ``audit()`` needs
        the guild cache. The launcher has already logged the same sentence to the bot log.
        """
        try:
            await self.wait_until_ready()
            # the pair is what the launcher recorded; the checker cannot know it is set when this runs
            await self.audit(message=utils.upgrade_message(*self.node.major_upgrade))  # type: ignore[arg-type]
        except Exception as ex:
            self.log.warning(f"Could not announce the pending major upgrade: {ex}")

    async def close(self):
        try:
            if self.audit_poll.is_running():
                self.audit_poll.cancel()
            await self.audit(message="Discord Bot stopped.")
        except Exception:
            pass
        self._cancel_delayed_ready()
        self.log.info('- Unloading Plugins ...')
        await super().close()
        self.log.info("- Plugins unloaded.")

    def _cancel_delayed_ready(self) -> None:
        """Cancel the delayed-ready tasks the connection may still be running.

        ``ConnectionState._delay_ready`` dispatches ``ready`` when it ends, and ``Client.close()``
        leaves ``Client.loop`` unset, so a task that outlives the close raises on that dispatch.
        """
        state = self._connection
        tasks = [getattr(state, '_ready_task', None), *getattr(state, '_ready_tasks', {}).values()]
        for task in tasks:
            if task and not task.done():
                task.cancel()

    @tasks.loop(seconds=30)
    async def audit_poll(self):
        guild = self.guilds[0]
        if self._audit_cursor is None:                     # never replay history
            self._audit_cursor = datetime.now(tz=timezone.utc)
            return
        try:
            async for entry in guild.audit_logs(limit=None, after=self._audit_cursor, oldest_first=True):
                self._audit_cursor = entry.created_at
                if entry.action not in (discord.AuditLogAction.member_update,
                                        discord.AuditLogAction.member_role_update):
                    continue
                member = await self.get_member(entry.target.id)
                if member:
                    before = self._member_snapshots.get(member.id)
                    self._member_snapshots[member.id] = discord.Member._copy(member)
                    if before and before.roles != member.roles:   # skip our own autorole + nick-only
                        self.dispatch('member_update', before, member)
        except discord.Forbidden:
            self.log.error("You need to give DCSServerBot the 'View Audit Log' permission.")
            self.audit_poll.cancel()

    @audit_poll.before_loop
    async def before_audit_poll(self):
        await self.wait_until_ready()

    @property
    def roles(self) -> dict[str, list[str | int]]:
        if not self._roles:
            self._roles = {
                "Admin": ["Admin"],
                "DCS Admin": ["DCS Admin"],
                "DCS": ["DCS"]
            } | self.locals.get('roles', {})
            if 'GameMaster' not in self._roles:
                self._roles['GameMaster'] = self._roles['DCS Admin']
            if 'Alert' not in self._roles:
                self._roles['Alert'] = self._roles['DCS Admin']
        return self._roles

    @property
    def filter(self) -> dict:
        return self.bus.filter

    @property
    def servers(self) -> dict[str, "Server"]:
        return self.bus.servers

    async def setup_hook(self) -> None:
        self.log.info('- Loading Plugins ...')
        # An update the launcher held back (a major version step, see run.py) is announced from here: the launcher
        # has no Discord connection, and this is where one exists and the audit channel is known.
        if self.node.major_upgrade:
            asyncio.create_task(self._announce_major_upgrade())
        # we need to keep the order for our default plugins...
        for plugin in self.plugins:
            await self.load_plugin(plugin.lower())
        # let the plugins register their admin web UI pages (no-op when no WebService runs on
        # this node). This mirrors where the Discord plugins are loaded: after the cogs, from the
        # same list, so a page and a command of one plugin can never disagree about loading.
        from core.plugin_manager import PluginManager
        self.plugin_manager = PluginManager(self.node)
        await self.plugin_manager.load_plugins(self.plugins)
        # clean up remote servers (if any)
        for key in [key for key, value in self.bus.servers.items() if value.is_remote]:
            self.bus.servers.pop(key)

    async def load_plugin(self, plugin: str) -> bool:
        try:
            await self.load_extension(f'plugins.{plugin.lower()}.commands')
            return True
        except ModuleNotFoundError:
            self.log.error(f'  - Plugin "{plugin.title()}" not found!')
        except commands.ExtensionNotFound:
            self.log.error(f'  - No commands.py found for plugin "{plugin.title()}"!')
        except commands.ExtensionAlreadyLoaded:
            self.log.warning(f'  - Plugin "{plugin.title()} was already loaded"')
        except commands.ExtensionFailed as ex:
            if ex.original and isinstance(ex.original, PluginError):
                self.log.error(f'  - {ex.original}')
            else:
                exc = ex.original if ex.original else ex
                self.log.error(f'  - Plugin "{plugin.title()} not loaded! {ex.name}: {exc}', exc_info=exc)
        except Exception as ex:
            self.log.exception(ex)
        self.log.warning(f'  => {plugin.title()} NOT loaded.')
        return False

    async def unload_plugin(self, plugin: str) -> bool:
        try:
            await self.unload_extension(f'plugins.{plugin.lower()}.commands')
            return True
        except commands.ExtensionNotFound:
            self.log.debug(f'- No init.py found for plugin "{plugin}!"')
            pass
        except commands.ExtensionNotLoaded:
            pass
        return False

    async def reload_plugin(self, plugin: str) -> bool:
        if await self.unload_plugin(plugin):
            return await self.load_plugin(plugin)
        else:
            return False

    def check_roles(self, roles: Iterable[str | int]):
        for role in roles:
            if not self.get_role(role):
                self.log.error(f"  => Role {role} not found in your Discord!")

    @staticmethod
    def _channel_path(channel: discord.abc.GuildChannel) -> str:
        """
        Helper: return 'category/channel' if the channel has a category,
        otherwise just 'channel'.
        """
        # Use ASCII‑safe names in the log (just like the original code)
        channel_name = channel.name.encode("utf-8", "replace").decode()

        if channel.category:  # `channel.category` is a CategoryChannel or None
            cat_name = channel.category.name.encode("ascii", "replace").decode()
            return f"{cat_name}/{channel_name}"
        return channel_name

    def check_channel(
        self,
        channel_id: int,
        permissions: Iterable[str] | None = None,
    ) -> bool:
        """
        Verify that the bot has the *required* permissions on the given channel.

        Parameters
        ----------
        channel_id : int
            Discord channel ID. `-1` is treated as a “no‑check” marker.
        permissions : Iterable[str] | None
            Permission names to check for (e.g. ``'view_channel'``).
            If omitted, the default set in ``const.DEFAULT_CHANNEL_PERMISSIONS`` is used.

        Returns
        -------
        bool
            ``True`` if *all* requested permissions are present; otherwise ``False``.
        """
        if channel_id == -1:
            # A sentinel value – we purposely skip the check.
            return True

        channel = self.get_channel(channel_id)
        if not channel:
            self.log.error(f"No channel with ID {channel_id} found!")
            return False

        # Make a *copy* so that the caller can pass in a mutable list without
        # accidentally mutating the defaults.
        required_perms: set[str] = set(permissions or DEFAULT_CHANNEL_PERMISSIONS)

        channel_name = self._channel_path(channel)
        channel_perms = channel.permissions_for(self.member)

        # ------------------------------------------------------------------
        # Iterate over the permission names and flag missing ones.
        # ------------------------------------------------------------------
        has_all = True
        for perm_name in required_perms:
            # If the attribute does not exist on the Permission object we
            # raise a clear error – this is a programming mistake, not a
            # runtime Discord issue.
            if not hasattr(channel_perms, perm_name):
                raise AttributeError(
                    f"Permission object has no attribute '{perm_name}'. "
                    "Check the spelling against the discord.py docs."
                )

            if not getattr(channel_perms, perm_name):
                self.log.error(
                    f"  => Permission '{perm_name.replace('_', ' ').title()}' "
                    f"missing for channel '{channel_name}'"
                )
                has_all = False

        return has_all

    def get_channel(self, channel_id: int, /) ->  GuildChannel | Thread | PrivateChannel | None:
        if channel_id == -1:
            return None
        return super().get_channel(channel_id)

    def get_role(self, role: str | int) -> discord.Role | None:
        if isinstance(role, int):
            return discord.utils.get(self.guilds[0].roles, id=role)
        elif isinstance(role, str):
            if role.isnumeric():
                return self.get_role(int(role))
            else:
                return discord.utils.get(self.guilds[0].roles, name=role)
        else:
            return None

    def mention_admin(self, server: "Server | None" = None) -> str:
        if server and server.locals.get('managed_by'):
            alert_roles = server.locals['managed_by']
        # use the default Alert role otherwise
        else:
            alert_roles = self.roles['Alert']
        try:
            mentions = ''.join([self.get_role(role).mention for role in alert_roles if role is not None])
        except AttributeError:
            self.log.error(f"Alert-Role {alert_roles} not found.")
            mentions = ""
        return mentions

    def _check_server_channels(self, server: "Server"):
        channels = {
            'status': DEFAULT_CHANNEL_PERMISSIONS,
            'chat': SEND_ONLY_CHANNEL_PERMISSIONS
        }
        if not self.locals.get('channels', {}).get('admin'):
            channels['admin'] = DEFAULT_CHANNEL_PERMISSIONS
        if server.locals.get('coalitions'):
            channels |= {
                'red': SEND_ONLY_CHANNEL_PERMISSIONS,
                'blue': SEND_ONLY_CHANNEL_PERMISSIONS
            }
        for c, perms in channels.items():
            channel_id = int(server.channels[Channel(c)])
            if channel_id != -1:
                self.check_channel(channel_id, perms)

    async def _warm_plot_path(self) -> None:
        """Render one throwaway figure off the loop so the first report does not pay the one-off."""
        milliseconds = await asyncio.get_running_loop().run_in_executor(PLOT_EXECUTOR, warm_plot_path)
        self.log.debug(f'- Plot path warm in {milliseconds:.0f} ms, '
                       f'matplotlib cache: {matplotlib_cache_dir()}')

    def schedule_plot_warm_up(self) -> asyncio.Task | None:
        """Schedule the plot warm-up of this process in the background, at most once.

        Returns the task it created, or ``None`` when one already exists. The caller never awaits it:
        a warm-up is a background cost, not part of anything that gates the login.
        """
        if self._plot_warm_up is not None:
            return None
        self._plot_warm_up = asyncio.create_task(self._warm_plot_path())
        return self._plot_warm_up

    async def on_ready(self):
        async def register_guild_name():
            async with self.node.cpool.connection() as conn:
                await conn.execute("UPDATE cluster SET guild_name = %s WHERE guild_id = %s",
                                   (self.guilds[0].name, self.guilds[0].id))

        try:
            if not self.guilds:
                self.log.error("You need to invite your bot to a Discord server!")
                raise FatalException()
            asyncio.create_task(register_guild_name())
            # the plot path costs ~13 s on its first figure per process: pay it here, in the
            # background, instead of on the first report
            self.schedule_plot_warm_up()
            if not self.synced:
                self.log.info(f'- Preparing Discord Bot "{self.user.name}" ...')
                member_count = self.guilds[0].member_count or 1
                if len(self.guilds) > 1:
                    self.log.warning('  => Your bot can only be installed in ONE Discord server. Fixing ...')
                    for guild in self.guilds:
                        if guild.id != self.node.guild_id:
                            await guild.leave()
                            self.log.warning(f'    - Left {guild.name}')
                elif self.node.guild_id != self.guilds[0].id:
                    raise FatalException(f"Change your guild_id in main.yaml to {self.guilds[0].id}!")
                elif member_count >= 10000 and self.locals.get("privileged_intents", True):
                    self.log.warning('Please set "privileged_intents: false" in your config/services/bot.yaml!')
                self.member = self.guilds[0].get_member(self.user.id)
                if not self.member:
                    raise FatalException("Can't access the bots user. Check your Discord server settings.")
                elif self.member.guild_permissions.administrator:
                    self.log.warning("DCSServerBot is running with administrative Discord-permissions! "
                                     "This is NOT recommended.")

                self.log.debug('  => Checking Roles & Channels ...')
                roles = set()
                for role in ['Admin', 'DCS Admin', 'Alert', 'DCS', 'GameMaster']:
                    roles |= set(self.roles[role])
                self.check_roles(roles)
                # check channels in bot.yaml
                channels = {
                    'audit': SEND_ONLY_WITH_EMBEDS_PERMISSIONS,
                    'admin': DEFAULT_CHANNEL_PERMISSIONS
                }
                for name, channel in self.locals.get('channels', {}).items():
                    self.check_channel(int(channel), channels.get(name, DEFAULT_CHANNEL_PERMISSIONS))
                # check channels in servers.yaml
                for server in self.servers.values():
                    if server.locals.get('coalitions'):
                        roles.clear()
                        roles.add(server.locals['coalitions']['blue_role'])
                        roles.add(server.locals['coalitions']['red_role'])
                        self.check_roles(roles)
                    try:
                        self._check_server_channels(server)
                    except KeyError:
                        self.log.error(f"  => Mandatory channel(s) missing for server {server.name} in servers.yaml!")

                self.log.info('  => Registering Discord Commands (this might take a bit) ...')
                self.tree.copy_global_to(guild=self.guilds[0])
                # Commands imported before this bot existed still need their parameter
                # trimming applied; this is the last moment it can be done before publishing.
                for cmd in self.tree.walk_commands():
                    if isinstance(cmd, Command):
                        cmd.bind(self)
                app_cmds = await self.tree.sync(guild=self.guilds[0])
                app_ids: dict[str, int] = {}
                for app_cmd in app_cmds:
                    app_ids[app_cmd.name] = app_cmd.id

                def set_mention(command: discord.app_commands.Command | discord.app_commands.Group, top_level_id: int):
                    command.mention = f"</{command.qualified_name}:{top_level_id}>"
                    if isinstance(command, Group):
                        for sub_command in command.commands:
                            set_mention(sub_command, top_level_id)

                for cmd in self.tree.get_commands(guild=self.guilds[0]):
                    if cmd.name in app_ids:
                        if isinstance(cmd, (Command, Group)):
                            set_mention(cmd, app_ids[cmd.name])
                        else:
                            cmd.mention = f"</{cmd.name}:{app_ids[cmd.name]}>"

                self.synced = True

                # run on_ready() in your plugins
                for cog in self.cogs.values():
                    asyncio.create_task(cog.on_ready())

                self.log.info('  => Discord Commands registered.')
                self.log.info('- Discord Bot started, accepting commands.')
                asyncio.create_task(self.audit(message="Discord Bot started."))
            else:
                self.log.warning('- Discord connection re-established.')
        except (discord.HTTPException, RuntimeError) as ex:
            raise FatalException(f"Discord connection error: {repr(ex)}")

    async def on_error(self, event_method: str, /, *args: Any, **kwargs: Any) -> None:
        ex = sys.exc_info()[1]
        if isinstance(ex, FatalException):
            self.log.exception(ex)
            exit(-2)
        await super().on_error(event_method, *args, **kwargs)

    async def on_command_error(self, ctx: commands.Context, err: Exception):
        if isinstance(err, commands.CommandNotFound):
            pass
        elif isinstance(err, commands.NoPrivateMessage):
            await ctx.send(f"{ctx.command.name} can't be used in a DM.")
        elif isinstance(err, commands.MissingRequiredArgument):
            await ctx.send(f"Usage: {ctx.prefix}{ctx.command.name} {ctx.command.signature}")
        elif isinstance(err, commands.errors.CheckFailure):
            await ctx.send(f"You don't have the permission to use {ctx.command.name}!")
        elif isinstance(err, commands.DisabledCommand):
            pass
        elif isinstance(err, TimeoutError) or isinstance(err, asyncio.TimeoutError):
            await ctx.send('A timeout occurred. Is the DCS server running?')
        else:
            self.log.exception(err)
            await ctx.send("An unknown exception occurred.")

    async def on_app_command_error(self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
        if isinstance(error, discord.app_commands.CommandNotFound):
            pass
        if interaction.response.is_done():
            send = interaction.followup.send
        else:
            send = interaction.response.send_message
        try:
            if isinstance(error, discord.app_commands.NoPrivateMessage):
                await send(f"{interaction.command.name} can't be used in a DM.")
            elif isinstance(error, discord.app_commands.CheckFailure):
                await send(f"You don't have the permission to use {interaction.command.name}!", ephemeral=True)
            elif isinstance(error, (TimeoutError, asyncio.TimeoutError)):
                await send('A timeout occurred. Is the DCS server running?', ephemeral=True)
            elif isinstance(error, discord.app_commands.TransformerError):
                await send(error, ephemeral=True)
            elif isinstance(error, discord.app_commands.CommandInvokeError):
                if error.original:
                    await send(repr(error.original), ephemeral=True)
                else:
                    await send(repr(error), ephemeral=True)
                self.log.exception(error)
            elif isinstance(error, discord.NotFound):
                await send("Command not found. Did you try it too early?", ephemeral=True)
            elif isinstance(error, discord.app_commands.AppCommandError):
                self.log.exception(error)
                await send(str(error))
            else:
                self.log.exception(error)
                await send("An unknown exception occurred.", ephemeral=True)
        except discord.NotFound:
            self.log.debug(f"Errormessage ignored, no interaction found: {error}")
            pass
        except Exception as ex:
            self.log.debug(f"Exception in on_app_command_error ignored: {ex}")
            pass

    async def reload(self, plugin: str | None = None) -> bool:
        if plugin:
            return await self.reload_plugin(plugin)
        else:
            rc = True
            for plugin in self.plugins:
                if plugin and not await self.reload_plugin(plugin):
                    rc = False
            return rc

    async def audit(self, message, *, user: discord.Member | str | None = None,
                    server: "Server | None" = None, node: Node | None = None,
                    mention: discord.Role | list[discord.Role] | None = None,
                    actor: str | None = None, **kwargs):
        # init node if not set
        if not node:
            node = self.node
        # init audit channel
        if not self.audit_channel:
            self.audit_channel = self.get_channel(self.locals.get('channels', {}).get('audit', -1))
        # if we have a server-specific audit channel, use this one
        if server and server.channels[Channel.AUDIT] != -1:
            audit_channel = self.get_channel(server.channels[Channel.AUDIT])
        else:
            audit_channel = self.audit_channel

        if audit_channel:
            if mention:
                if isinstance(mention, list):
                    content = ''.join([role.mention for role in mention])
                else:
                    content = mention.mention
            else:
                content = None
            if not user:
                member = self.member
            elif isinstance(user, str):
                member = await self.get_member_by_ucid(user) if utils.is_ucid(user) else None
            else:
                member = user
            # the actor lives in the entry's own column; a web action's author IS the bot in the
            # channel, so the render puts the token back in front of the sentence
            display = f'{actor} {message}' if actor else message
            embed = discord.Embed(color=discord.Color.blue())
            if member:
                embed.set_author(name=member.display_name, icon_url=member.avatar)
                if 'error' in kwargs:
                    embed.set_thumbnail(url="https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/warning.png?raw=true")
                if member != self.member:
                    embed.description = f'<@{member.id}> ' + display
                else:
                    embed.description = display
            else:
                embed.description = display
            if isinstance(user, str):
                embed.add_field(name='UCID', value=user)
            if server:
                embed.add_field(name='Server', value=server.display_name)
            if kwargs:
                for name, value in kwargs.items():
                    embed.add_field(
                        name=name.title(),
                        value=value.mention if isinstance(value, discord.Member) else
                        value[:1024] if isinstance(value, str) else
                        str(value),
                        inline=False
                    )
            embed.set_footer(text=datetime.now(timezone.utc).strftime("%y-%m-%d %H:%M:%S"))
            try:
                await audit_channel.send(content=content, embed=embed,
                                         allowed_mentions=discord.AllowedMentions(replied_user=False))
            except discord.errors.HTTPException as ex:
                # ignore rate limits
                if ex.code != 429:
                    raise
                self.log.warning("Audit message discarded due to Discord rate limits: " + message)
            except ClientError:
                self.log.warning("Audit message discarded due to connection issue: " + message)

        await record_audit(
            self.apool, node=node.name, event=message,
            server_name=server.name if server else None,
            actor=actor,
            discord_id=user.id if isinstance(user, discord.Member) else None,
            ucid=user if isinstance(user, str) else None)

    def get_admin_channel(self, server: "Server | None" = None) -> discord.TextChannel | None:
        admin_channel = self.locals.get('channels', {}).get('admin')
        if not admin_channel:
            if server:
                admin_channel = int(server.channels.get(Channel.ADMIN, -1))
            else:
                return None
        return self.get_channel(admin_channel)

    async def _fetch_member(self, user_id: int) -> discord.Member | None:
        """One REST fetch of a guild member; ``None`` when Discord answers 404."""
        try:
            return await self.guilds[0].fetch_member(user_id)
        except discord.NotFound:
            return None
        except (discord.HTTPException, ClientError) as ex:
            self.log.warning(f"Could not fetch member {user_id}: {ex}")
            raise

    def _member_cache_lookup(self, user_id: int) -> tuple[bool, discord.Member | None]:
        """The cached answer for *user_id*, and whether it is still valid."""
        cache = getattr(self, '_member_cache', None)
        if cache is None:
            cache = self._member_cache = OrderedDict()
        entry = cache.get(user_id)
        if entry is None:
            return False, None
        member, deadline = entry
        if deadline <= time.monotonic():
            cache.pop(user_id, None)
            return False, None
        cache.move_to_end(user_id)
        return True, member

    def _member_cache_store(self, user_id: int, member: discord.Member | None) -> None:
        """Cache one answer, evicting the oldest entry above MEMBER_CACHE_MAX."""
        cache = getattr(self, '_member_cache', None)
        if cache is None:
            cache = self._member_cache = OrderedDict()
        ttl = MEMBER_CACHE_TTL if member else MEMBER_MISS_TTL
        cache[user_id] = (member, time.monotonic() + ttl)
        cache.move_to_end(user_id)
        while len(cache) > MEMBER_CACHE_MAX:
            cache.popitem(last=False)

    async def _fetch_member_bounded(self, user_id: int) -> tuple[int, discord.Member | None]:
        """One fetch behind the process-wide ceiling, bounded by MEMBER_FETCH_TIMEOUT."""
        async with _fetch_semaphore():
            try:
                async with asyncio.timeout(MEMBER_FETCH_TIMEOUT):
                    return user_id, await self._fetch_member(user_id)
            except TimeoutError:
                _warn_throttled(
                    self.log, 'timeout',
                    f"Member fetch timed out after {MEMBER_FETCH_TIMEOUT}s for {user_id}; "
                    f"the caller falls back to the stored name ({_caller_location()})")
                return user_id, None
            except (discord.HTTPException, ClientError):
                return user_id, None

    def _track(self, member: discord.Member | None) -> discord.Member | None:
        """Remember the member's state so the audit poller has a 'before'."""
        if member:
            self._member_snapshots.setdefault(member.id, discord.Member._copy(member))
        return member

    async def get_member(self, user_id: int, fetch: bool = True) -> discord.Member | None:
        """Resolve one member: guild cache, then the member cache, then one bounded REST fetch."""
        if user_id in (-1, None):
            return None
        user_id = int(user_id)
        member = self.guilds[0].get_member(user_id)
        if member or not fetch:
            return self._track(member)
        cached, member = self._member_cache_lookup(user_id)
        if cached:
            return self._track(member)
        _, member = await self._fetch_member_bounded(user_id)
        self._member_cache_store(user_id, member)
        return self._track(member)

    async def get_members(self, user_ids: Iterable[int], fetch: bool = True,
                          concurrency: int = 5, budget: int | None = None) -> dict[int, discord.Member]:
        """Resolve several members at once: caches first, then a bounded number of REST calls.

        Of the ids neither cache answers, at most ``budget`` (default ``MEMBER_FETCH_BUDGET``) are
        fetched on a fixed worker pool; the rest stay out of the result and the caller falls back
        to the stored name. ``concurrency`` sizes that pool and is capped by the process-wide
        ceiling, so it can lower the parallelism of this call and never raise it.
        """
        guild = self.guilds[0]
        ids = {i for i in (int(x) if x is not None else 0 for x in user_ids) if i > 0}
        members: dict[int, discord.Member] = {}
        missing: list[int] = []
        for user_id in sorted(ids):
            member = guild.get_member(user_id)
            if member is None:
                cached, member = self._member_cache_lookup(user_id)
                if not cached:
                    missing.append(user_id)
            if member:
                members[user_id] = member
        if not fetch or not missing:
            return members
        limit = MEMBER_FETCH_BUDGET if budget is None else max(0, budget)
        accepted = missing[:limit]
        if len(accepted) < len(missing):
            _warn_throttled(
                self.log, 'truncated',
                f"get_members truncated a request: requested {len(missing)}, accepted {len(accepted)} "
                f"(MEMBER_FETCH_BUDGET={MEMBER_FETCH_BUDGET}) from {_caller_location()}")
        if not accepted:
            return members
        queue: asyncio.Queue[int] = asyncio.Queue()
        for user_id in accepted:
            queue.put_nowait(user_id)
        slots = max(1, min(int(concurrency or 1), MEMBER_FETCH_CEILING))

        async def _worker() -> None:
            while True:
                try:
                    user_id = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                _, member = await self._fetch_member_bounded(user_id)
                self._member_cache_store(user_id, member)
                if member:
                    members[user_id] = member

        await asyncio.gather(*[_worker() for _ in range(slots)])
        return members

    async def get_member_or_name_by_ucid(self, ucid: str, verified: bool = False) -> discord.Member | str | None:
        async with self.apool.connection() as conn:
            cursor = await conn.execute("SELECT discord_id, name, manual FROM players WHERE ucid = %s", (ucid, ))
            row = await cursor.fetchone()
            if not row:
                return None
            if verified and row[2] is False:
                return row[1]
            return await self.get_member(row[0]) or row[1]

    async def get_ucid_by_member(self, member: discord.Member, verified: bool | None = False) -> str | None:
        async with self.apool.connection() as conn:
            sql = 'SELECT ucid FROM players WHERE discord_id = %s AND LENGTH(ucid) = 32 '
            if verified:
                sql += 'AND manual IS TRUE '
            sql += 'ORDER BY last_seen DESC'
            cursor = await conn.execute(sql, (member.id, ))
            if cursor.rowcount >= 1:
                return (await cursor.fetchone())[0]
            else:
                return None

    async def get_member_by_ucid(self, ucid: str, verified: bool | None = False) -> discord.Member | None:
        async with self.apool.connection() as conn:
            sql = 'SELECT discord_id FROM players WHERE ucid = %s AND discord_id <> -1'
            if verified:
                sql += ' AND manual IS TRUE'
            cursor = await conn.execute(sql, (ucid, ))
            if cursor.rowcount == 1:
                return await self.get_member((await cursor.fetchone())[0])
            else:
                return None

    async def match_user(self, data: dict, rematch=False) -> discord.Member | None:
        if not self.intents.members:
            return None  # auto-matching needs the full member list
        if not rematch:
            member = await self.get_member_by_ucid(data['ucid'])
            if member:
                return member
        return utils.match(data['name'], [x for x in self.get_all_members() if not x.bot])

    def get_servers(self, manager: discord.Member | None = None) -> dict[str, "Server"]:
        def check_server_roles(server: "Server") -> bool:
            return utils.holds_scope(server.locals.get('managed_by'), utils.member_scope_tokens(manager))

        return {k: v for k,v in self.servers.items() if check_server_roles(v)}

    def get_server(self, ctx: discord.Interaction | discord.Message | str, *,
                   admin_only: bool | None = False) -> "Server | None":

        all_servers = self.get_servers(
            manager=ctx.user if isinstance(ctx, discord.Interaction) else ctx.author if isinstance(ctx, discord.Message) else None
        )
        if len(all_servers) == 1:
            server = next(iter(all_servers.values()))
            if admin_only:
                if ctx.channel.id in [
                    int(self.locals.get('channels', {}).get('admin', 0)),
                    int(server.locals.get('channels', {}).get('admin', 0))
                ]:
                    return server
                else:
                    return None
            else:
                return server

        for server_name, server in all_servers.items():
            if isinstance(ctx, str):
                if server_name == ctx:
                    return server
            else:
                if server.status == Status.UNREGISTERED:
                    continue
                for channel in [Channel.ADMIN, Channel.STATUS, Channel.EVENTS, Channel.CHAT,
                                Channel.COALITION_BLUE_EVENTS, Channel.COALITION_BLUE_CHAT,
                                Channel.COALITION_RED_EVENTS, Channel.COALITION_RED_CHAT]:
                    if int(server.locals.get('channels', {}).get(channel.value, -1)) != -1 and \
                            server.channels[channel] == ctx.channel.id:
                        return server
        return None

    async def fetch_embed(self, embed_name: str, channel: GuildChannel, server: "Server | None" = None):
        async with self.apool.connection() as conn:
            # check if we have a message persisted already
            cursor = await conn.execute("""
                SELECT embed, thread
                FROM message_persistence
                WHERE server_name IS NOT DISTINCT FROM %s 
                  AND embed_name = %s
            """, (server.name if server else None, embed_name))
            row = await cursor.fetchone()

        message = None
        if row:
            try:
                if channel.type == discord.ChannelType.forum:
                    thread = channel.get_thread(row[1])
                    if thread:
                        message = await thread.fetch_message(row[0])
                else:
                    message = await channel.fetch_message(row[0])
            except discord.errors.NotFound:
                pass
            except discord.errors.DiscordException as ex:
                self.log.warning(f"Error during update of embed {embed_name}: " + str(ex))
                raise
            except Exception as ex:
                self.log.exception(ex)
                raise
        return message

    async def setEmbed(self, *, embed_name: str, embed: discord.Embed, channel_id: Channel | int = Channel.STATUS,
                       file: discord.File | None = None, server: "Server | None" = None) -> discord.Message | None:
        lock = self._locks.setdefault((server.name if server else 'MASTER', embed_name), asyncio.Lock())
        async with lock:
            # do not update any embed if the session is closed already
            if self.is_closed():
                return None
            if server and isinstance(channel_id, Channel):
                channel_id = int(server.channels.get(channel_id, -1))
                # we should not write to this channel
                if channel_id == -1:
                    return None
            elif isinstance(channel_id, str):
                channel_id = int(channel_id)

            # find the channel
            channel = self.get_channel(channel_id)
            if not channel:
                try:
                    channel = await self.fetch_channel(channel_id)
                except discord.NotFound:
                    pass
                except discord.Forbidden:
                    self.log.error("No permission to fetch channels!")
                except Exception as ex:
                    self.log.exception(ex)
            if not channel:
                self.log.error(f"Channel {channel_id} not found, can't add or change an embed in there!")
                return None

            # try to read an already existing message
            try:
                message = await self.fetch_embed(embed_name, channel, server)
            except Exception:
                self.log.debug(f"Can't update embed {embed_name}, skipping.")
                return None

            if message:
                try:
                    if not file:
                        await message.edit(embed=embed, attachments=[])
                    else:
                        await message.edit(embed=embed, attachments=[file])
                    return message
                except Exception:
                    self.log.debug(f"Can't update embed {embed_name}, skipping.")
                    return None
            else:
                if channel.type == discord.ChannelType.forum:
                    for thread in channel.threads:
                        if thread.name.startswith(server.name):
                            message = await thread.send(embed=embed, file=file)
                            break
                    else:
                        thread = await channel.create_thread(name=server.name, auto_archive_duration=10080,
                                                             embed=embed, file=file)
                        message = thread.message
                        thread = thread.thread
                else:
                    message = await channel.send(embed=embed, file=file)
                    thread = None
                async with self.apool.connection() as conn:
                    await conn.execute("""
                        INSERT INTO message_persistence (server_name, embed_name, embed, thread) 
                        VALUES (%s, %s, %s, %s) 
                        ON CONFLICT ON CONSTRAINT uq_message_persistence_norm 
                        DO UPDATE SET embed=excluded.embed, thread=excluded.thread
                    """, (server.name if server else None, embed_name, message.id,
                          thread.id if thread else None))
                return message
