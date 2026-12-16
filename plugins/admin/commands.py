import aiofiles
import asyncio
import discord
import json
import os
import shutil

from core import utils, Plugin, Server, command, Node, UploadStatus, Group, Instance, Status, PlayerType, \
    PaginationReport, get_translation, DISCORD_FILE_SIZE_LIMIT, DEFAULT_PLUGINS, ServiceRegistry, NodeTransformer, \
    InstallException, InstallableExtension, ConfigView, ServerUploadHandler
from core.actions import ActionContext, call_action
from core.data.maintenance import ServerMaintenanceManager
from core.data.node import UPDATE_SERVERS_UP, UPDATE_STOOD_BY
from discord import app_commands
from discord.ext import commands
from discord.ui import TextInput, Modal
from discord.utils import MISSING
from datetime import datetime, timezone
from io import BytesIO
from plugins.admin import healthcheck as healthchecks
from plugins.admin.listener import AdminEventListener
from plugins.admin.views import CleanupView
from plugins.admin.webadmin import webadmin_group
from plugins.modmanager.commands import get_installed_mods
from plugins.scheduler.views import ServerConfigView
from services.bot import DCSServerBot
from services.modmanager import ModManagerService
from typing import Any, Literal
from zipfile import ZipFile, ZIP_DEFLATED

_ = get_translation(__name__.split('.')[1])


class BanServerTransformer(utils.ServerTransformer):
    """``ServerTransformer`` that leaves an EMPTY value empty.

    The parent maps a missing value to the interaction's own server
    (``interaction.client.get_server``), which would silently scope an omitted ``/dcs ban`` to
    whatever channel it was typed in. An empty value here means "the issuer's own scope" and must
    stay distinguishable from a named server.
    """

    async def transform(self, interaction: discord.Interaction, value: str | None):  # type: ignore[override]
        return await super().transform(interaction, value) if value else None


def _ban_targets(member, servers: dict, admin_roles=None) -> list[str]:
    """The servers a ban issued by *member* covers: :func:`core.utils.discord.member_ban_targets`.

    *admin_roles* is the bot's configured Admin role (``self.bot.roles['Admin']``): an issuer
    holding it is unrestricted and the ban is bot-wide.
    """
    return utils.member_ban_targets(member, servers, admin_roles)


def _ban_scope_label(targets: list[str]) -> str:
    """The human-readable scope of a ban the ``server_name`` rows of *targets* cover."""
    return _("all servers") if not targets else ", ".join(targets)


def _suggested_executor_threads() -> int:
    """The value the healthcheck suggests for ``database.executor_threads``: one per core, floor 8."""
    return max(8, os.cpu_count() or 0)


async def bans_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    return [
        app_commands.Choice[int](name=f"{x['name']} ({x['ucid']})" if x['name'] else x['ucid'], value=x['ucid'])
        for x in await interaction.client.bus.bans()
        if not current or (x['name'] and current.casefold() in x['name'].casefold()) or current.casefold() in x['ucid']
    ][:25]


async def available_modules_autocomplete(interaction: discord.Interaction,
                                         current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    try:
        node = await utils.NodeTransformer().transform(interaction, interaction.namespace.node)
        available_modules = (set(await node.get_available_modules()) -
                             set(await node.get_installed_modules()))
        return [
            app_commands.Choice[str](name=x, value=x)
            for x in available_modules
            if 0 < len(x) <= 100 and (not current or current.casefold() in x.casefold())
        ][:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


async def installed_modules_autocomplete(interaction: discord.Interaction,
                                         current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    try:
        node = await utils.NodeTransformer().transform(interaction, interaction.namespace.node)
        available_modules = await node.get_installed_modules()
        return [
            app_commands.Choice[str](name=x, value=x)
            for x in available_modules
            if not current or current.casefold() in x.casefold()
        ][:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


async def label_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    try:
        server: Server = await utils.ServerTransformer().transform(interaction, interaction.namespace.server)
        if not server:
            return []
        config = interaction.client.cogs['Admin'].get_config(server)
        return [
            app_commands.Choice[str](name=x['label'], value=x['label']) for x in config['downloads']
            if (
                    (not current or current.casefold() in x['label'].casefold()) and
                    (not x.get('discord') or utils.check_roles(x['discord'], interaction.user)) and
                    not utils.is_restricted(interaction)
            )
        ][:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


async def _mission_file_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    try:
        server: Server = await utils.ServerTransformer().transform(interaction, interaction.namespace.server)
        file_list = await server.getAllMissionFiles()
        exp_base = await server.get_missions_dir()
        return [
            app_commands.Choice[str](name=os.path.relpath(x[0], exp_base), value=os.path.relpath(x[1], exp_base))
            for x in file_list
            if not current or current.casefold() in os.path.relpath(x[0], exp_base).casefold()
        ][:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


async def file_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    try:
        server: Server = await utils.ServerTransformer().transform(interaction, interaction.namespace.server)
        if not server:
            return []
        label = interaction.namespace.what
        # missions will be handled differently
        if label == 'Missions':
            return await _mission_file_autocomplete(interaction, current)
        config = interaction.client.cogs['Admin'].get_config(server)
        try:
            config = next(x for x in config['downloads'] if x['label'] == label)
        except StopIteration:
            return []

        # check if we are allowed to display the list
        if (
            (config.get('discord') and not utils.check_roles(config['discord'], interaction.user)) or
                utils.is_restricted(interaction)
        ):
            return []

        base_dir = utils.format_string(config['directory'], server=server)
        exp_base, file_list = await server.node.list_directory(base_dir, pattern=config['pattern'], traverse=True)
        return [
            app_commands.Choice[str](name=os.path.relpath(x, exp_base), value=os.path.relpath(x, exp_base))
            for x in file_list
            if not current or current.casefold() in os.path.relpath(x, base_dir).casefold()
        ][:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


async def plugins_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    return [
        app_commands.Choice[str](name=str(x), value=x.lower())
        for x in sorted(interaction.client.cogs.keys())
        if not current or current.casefold() in x.casefold()
    ][:25]


async def uninstallable_plugins(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    installed = set([x for x in interaction.client.node.plugins]) - set(DEFAULT_PLUGINS)
    return [
        app_commands.Choice[str](name=x.capitalize(), value=x.lower())
        for x in sorted(installed)
        if not current or current.casefold() in x.casefold()
    ][:25]


async def installable_plugins(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    installed = set([x for x in interaction.client.node.plugins])
    available = set([d for d in os.listdir('plugins') if d not in ['__pycache__'] and os.path.isdir(os.path.join('plugins', d))])
    return [
        app_commands.Choice[str](name=x.capitalize(), value=x)
        for x in sorted(available - installed)
        if not current or current.casefold() in x.casefold()
    ][:25]


async def get_dcs_branches(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    current_branch, _ = await interaction.client.node.get_dcs_branch_and_version()
    testing = (interaction.client.node.locals.get('DCS', {}).get('user') is not None)
    if 'dcs_server' not in current_branch:
        branches = [('Release', 'release')]
        if testing:
            branches.append(('Testing', 'testing'))
            branches.append(('Nightly', 'nightly'))
    else:
        branches = [('Release', 'dcs_server.release')]
        if testing:
            branches.append(('Testing', 'dcs_server.testing'))
            branches.append(('Nightly', 'dcs_server.nightly'))
    return [
        app_commands.Choice[str](name=x[0], value=x[1])
        for x in branches
        if not current or current.casefold() in x[0].casefold()
    ][:25]


async def get_dcs_versions(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    branch = interaction.namespace.branch
    if not branch:
        node = await NodeTransformer().transform(interaction, interaction.namespace.node)
        branch, _ = await node.get_dcs_branch_and_version()
    versions = await interaction.client.node.get_available_dcs_versions(branch)
    return [
        app_commands.Choice[str](name=x, value=x)
        for x in versions[::-1][:25]
        if not current or current.casefold() in x.casefold()
    ][:25]


async def all_servers_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    async with interaction.client.apool.connection() as conn:
        cursor = await conn.execute("""
            SELECT server_name 
            FROM servers 
            WHERE server_name ILIKE %s 
            ORDER BY server_name
            LIMIT 25
        """, ('%' + current + '%', ))
        return [
            app_commands.Choice[str](name=row[0], value=row[0])
            async for row in cursor
        ]


async def extensions_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    server: Server = await utils.ServerTransformer().transform(interaction, interaction.namespace.server)
    extensions = await server.list_extensions()
    current = current.casefold()
    return [
        app_commands.Choice[str](name=x, value=x)
        for x in extensions
        if not current or current in x.casefold()
    ][:25]


async def enabled_extensions_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    server: Server = await utils.ServerTransformer().transform(interaction, interaction.namespace.server)
    extensions = await server.list_extensions(active=True)
    current = current.casefold()
    return [
        app_commands.Choice[str](name=x, value=x)
        for x in extensions
        if not current or current in x.casefold()
    ][:25]


async def disabled_extensions_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    server: Server = await utils.ServerTransformer().transform(interaction, interaction.namespace.server)
    extensions = await server.list_extensions(active=False)
    current = current.casefold()
    return [
        app_commands.Choice[str](name=x, value=x)
        for x in extensions
        if not current or current in x.casefold()
    ][:25]


class Admin(Plugin[AdminEventListener]):

    def read_locals(self) -> dict:
        config = super().read_locals()
        if not config:
            self.log.info('  - No admin.yaml found, copying the sample.')
            shutil.copyfile('samples/plugins/admin.yaml', os.path.join(self.node.config_dir, 'plugins', 'admin.yaml'))
            config = super().read_locals()
        return config

    dcs = Group(name="dcs", description=_("Commands to manage your DCS installations"))
    webadmin = webadmin_group

    @dcs.command(description=_('Bans a user by name or ucid'))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.rename(_server="server")
    @app_commands.describe(_server=_("Server to ban on (empty = all of your servers, or every server)"))
    async def ban(self, interaction: discord.Interaction,
                  user: app_commands.Transform[discord.Member | str, utils.UserTransformer(
                      sel_type=PlayerType.PLAYER)],
                  _server: app_commands.Transform[Server, BanServerTransformer] | None = None):

        class BanModal(Modal):
            reason = TextInput(label=_("Reason"), max_length=80, required=True)
            period = TextInput(label=_("Days (empty = forever)"), required=False)

            def __init__(self, user: discord.Member | str):
                super().__init__(title=_("Ban Details"))
                self.user = user

            async def on_submit(derived, interaction: discord.Interaction):
                ephemeral = utils.get_ephemeral(interaction)
                days = int(derived.period.value) if derived.period.value else None
                if isinstance(derived.user, discord.Member):
                    ucid = await self.bot.get_ucid_by_member(derived.user)
                    if not ucid:
                        await interaction.response.send_message(
                            _("Member {} is not linked!").format(derived.user.mention), ephemeral=True)
                        return
                    name = derived.user.display_name
                elif utils.is_ucid(derived.user):
                    ucid = derived.user
                    # check if we should ban a member
                    name = await self.bot.get_member_or_name_by_ucid(ucid)
                    if isinstance(name, discord.Member):
                        name = name.display_name
                    elif not name:
                        name = ucid
                else:
                    await interaction.response.send_message(_("{} is not a valid UCID!").format(user),
                                                            ephemeral=ephemeral)
                    return
                targets: list[str] = [_server.name] if _server else _ban_targets(
                    interaction.user, self.bot.servers, self.bot.roles['Admin'])
                stamp = datetime.now(tz=timezone.utc)
                for target in targets or [None]:
                    await self.bus.ban(ucid, interaction.user.display_name, derived.reason.value, days,
                                       server_name=target, banned_at=stamp)
                await interaction.response.send_message(
                    _("Player {} banned on {}").format(name, _ban_scope_label(targets)) +
                    (_(" for {} days.").format(days) if days else "."),
                    ephemeral=ephemeral)
                await self.bot.audit(f'banned player {name} (ucid={ucid} with reason "{derived.reason.value}"' +
                                     (f' for {days} days.' if days else ' permanently.') +
                                     f' on {_ban_scope_label(targets)}.', user=interaction.user)

            async def on_error(derived, _: discord.Interaction, error: Exception) -> None:
                self.log.exception(error)

        await interaction.response.send_modal(BanModal(user))

    @dcs.command(description=_('Unbans a user by name or ucid'))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.rename(ucid="user")
    @app_commands.autocomplete(ucid=bans_autocomplete)
    async def unban(self, interaction: discord.Interaction, ucid: str):
        # the same issuer scope the ban uses: a narrowed issuer clears their own servers' rows only,
        # an unscoped one (no target) clears every row of that ucid
        targets = _ban_targets(interaction.user, self.bot.servers, self.bot.roles['Admin'])
        cleared = 0
        for target in targets or [None]:
            cleared += await self.bus.unban(ucid, target)
        name = await self.bot.get_member_or_name_by_ucid(ucid)
        if isinstance(name, discord.Member):
            name = name.display_name
        elif not name:
            name = ucid
        if cleared:
            message = _("Player {} unbanned on {}.")
            audit = f'unbanned player {name} (ucid={ucid})'
        else:
            message = _("Player {} was not banned on {}.")
            audit = f'did not unban player {name} (ucid={ucid}): no ban in scope'
        await interaction.response.send_message(message.format(name, _ban_scope_label(targets)),
                                                ephemeral=utils.get_ephemeral(interaction))
        await self.bot.audit(audit, user=interaction.user)

    @dcs.command(description=_('Shows active bans'))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.autocomplete(user=bans_autocomplete)
    async def bans(self, interaction: discord.Interaction, user: str):
        try:
            ban = next(x for x in await self.bus.bans() if x['ucid'] == user)
        except StopIteration:
            await interaction.response.send_message(_("User with UCID {} is not banned.").format(user), ephemeral=True)
            return
        embed = discord.Embed(title=_('Ban Information'), color=discord.Color.blue())
        if ban['discord_id'] != -1:
            user = self.bot.get_user(ban['discord_id'])
        else:
            user = None
        embed.add_field(name=_("User"),
                        value=user.mention if user else ban['name'] if ban['name'] else _('<unknown>'))
        if ban['banned_until'].year == 9999:
            until = _('never')
        else:
            time_obj = ban['banned_until']
            until = f'<t:{int(time_obj.timestamp())}:R>\n({time_obj.strftime("%y-%m-%d %H:%Mz")})'
        embed.add_field(name=_("Banned by"),
                        value=ban['banned_by'])
        embed.add_field(name=_("Scope"),
                        value=_ban_scope_label(ban.get('server_name') or []))
        embed.add_field(name=_("Expires"),
                        value=until)
        embed.add_field(name=_('Reason'),
                        value=ban['reason'])
        await interaction.response.send_message(embed=embed, ephemeral=utils.get_ephemeral(interaction))

    @dcs.command(name="update", description=_('Update your DCS installations'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('DCS Admin')
    @app_commands.describe(warn_time=_("Time in seconds to warn users before shutdown"))
    @app_commands.autocomplete(branch=get_dcs_branches)
    @app_commands.autocomplete(version=get_dcs_versions)
    async def dcs_update(self, interaction: discord.Interaction,
                         node: app_commands.Transform[Node, utils.NodeTransformer],
                         warn_time: app_commands.Range[int, 0] = 60,
                         announce: bool = True,
                         branch: str | None = None,
                         version: str | None = None,
                         force: bool | None = False):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(thinking=True, ephemeral=ephemeral)
        _branch, old_version = await node.get_dcs_branch_and_version()
        if not branch:
            branch = _branch
        try:
            new_version = version or await node.get_latest_version(branch)
        except Exception:
            await interaction.followup.send(_("Can't get version information from ED, possible auth-server outage!"),
                                            ephemeral=True)
            return

        if not force:
            if old_version == new_version and branch == _branch:
                await interaction.followup.send(
                    _('Your installed version {version} is the latest on branch {branch}.').format(version=old_version,
                                                                                                   branch=branch),
                    ephemeral=ephemeral)
                return
            elif new_version:
                if not await utils.yn_question(
                        interaction, _('Would you like to update from version {old_version}@{old_branch} to '
                                       '{new_version}@{new_branch}?\nAll running DCS servers will be shut down!'
                                       ).format(old_version=old_version, old_branch=_branch, new_version=new_version,
                                                new_branch=branch), ephemeral=ephemeral):
                    await interaction.followup.send(_("Aborted."))
                    return
            else:
                await interaction.followup.send(
                    _("Can't update branch {}. You might need to provide proper DCS credentials to do so.").format(branch),
                    ephemeral=ephemeral)
                return

        msg = await interaction.followup.send(_("Updating DCS World to the newest version, please wait ..."),
                                        ephemeral=ephemeral)
        try:
            rc = await node.dcs_update(warn_times=[warn_time] or [120, 60], branch=branch, version=new_version,
                                       announce=announce, actor=interaction.user.display_name)
            if rc == 0:
                branch, new_version = await node.get_dcs_branch_and_version()
                await msg.edit(content=_("DCS updated to version {version}@{branch} on node {name}."
                                         ).format(version=new_version, branch=branch, name=node.name))
                await self.bot.audit(f"updated DCS from {old_version} to {new_version} on node {node.name}.",
                                     user=interaction.user)
            elif rc == UPDATE_STOOD_BY:
                await msg.edit(
                    content=_("DCS World on node {name} was not updated: another cluster is updating the shared "
                              "DCS installation right now.").format(name=node.name)
                )
            elif rc == UPDATE_SERVERS_UP:
                await msg.edit(
                    content=_("DCS World on node {name} was not updated: servers on the shared DCS installation "
                              "were still running, so the installer was not started.").format(name=node.name)
                )
            elif rc == 2:
                await msg.edit(
                    content=_("DCS World update on node {name} was aborted (check disk space)!").format(name=node.name)
                )
            elif rc in [3, 350]:
                branch, new_version = await node.get_dcs_branch_and_version()
                await msg.edit(
                    content=_("DCS World updated to version {version}@{branch} on node {name}.\n"
                              "The updater has requested a **reboot** of the system!").format(
                    version=new_version, branch=branch, name=node.name)
                )
            else:
                await msg.edit(
                    content=_("Error while updating DCS on node {name}, code={rc}, message={message}").format(
                        name=node.name, rc=rc, message=utils.get_win32_error_message(rc)))
        except (TimeoutError, asyncio.TimeoutError):
            await interaction.followup.send(
                content=_("The update takes longer than 10 minutes, please check back regularly, if it has finished."),
                ephemeral=True)

    @dcs.command(description=_('Repair your DCS installations'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('DCS Admin')
    @app_commands.describe(warn_time=_("Time in seconds to warn users before shutdown"))
    async def repair(self, interaction: discord.Interaction,
                     node: app_commands.Transform[Node, utils.NodeTransformer],
                     slow: bool | None = False, check_extra_files: bool | None = False,
                     warn_time: app_commands.Range[int, 0] = 60):
        ephemeral = utils.get_ephemeral(interaction)
        if not await utils.yn_question(
                interaction,
                _("Do you want to run a DCS World repair on node {name}?").format(name=node.name)
        ):
            await interaction.followup.send(_("Aborted."))
            return

        await self.bot.audit(f"started a repair of DCS World on node {node.name}.", user=interaction.user)
        msg = await interaction.followup.send(_("Repairing DCS World, please wait ..."), ephemeral=ephemeral)
        try:
            rc = await node.dcs_repair(
                warn_times=[warn_time] or [120, 60],
                slow=slow,
                check_extra_files=check_extra_files
            )
            if rc == 0:
                await msg.edit(content=_("DCS World repaired on node {}.").format(node.name))
                await self.bot.audit(f"repaired DCS World on node {node.name}.", user=interaction.user)
            elif rc == 1:
                branch, version = await node.get_dcs_branch_and_version()
                tempfolder = f"DCS.{branch.replace('.', '')}"
                path = f"%TEMP%\\{tempfolder}\\autoupdate_templog.txt"
                try:
                    file = await node.read_file(path)
                except FileNotFoundError:
                    await msg.edit(
                        content=_("Error while repairing DCS World on node {name}. "
                                  "Check your autoupdater_log.txt").format(name=node.name))
                    return
                await msg.edit(content=_("Repair of DCS World failed on node {}.").format(node.name))
                await interaction.followup.send(file=discord.File(BytesIO(file), "autoupdate_templog.txt"),
                                                ephemeral=ephemeral)
            elif rc == 2:
                await msg.edit(
                    content=_("The repair of DCS World was cancelled on node {name}.").format(name=node.name))
            elif rc == -1:
                path = os.path.join("logs", "dcs_repair.log")
                try:
                    file = await node.read_file(path)
                except FileNotFoundError:
                    await msg.edit(
                        content=_("Error while repairing DCS World on node {name}. "
                                  "Check your dcs_repair.log").format(name=node.name))
                    return
                await msg.edit(content=_("Repair of DCS World failed on node {}.").format(node.name))
                await interaction.followup.send(file=discord.File(BytesIO(file), "dcs_repair.log"),
                                                ephemeral=ephemeral)
            elif rc == -2:
                await msg.edit(
                    content=_("You cannot run a DCS repair on a headless system without an active session!"))

        except (TimeoutError, asyncio.TimeoutError):
            await interaction.followup.send(
                content=_("The repair takes longer than 10 minutes. It will generate an audit message when finished."),
                ephemeral=True)
        except PermissionError as ex:
            await msg.edit(
                content=_("Could not repair DCS World on node {name} due to a permission error: {error}").format(
                    name=node.name, error=repr(ex)))

    @dcs.command(name='install', description=_('Install modules in your DCS server'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(module=available_modules_autocomplete)
    async def _install(self, interaction: discord.Interaction,
                       node: app_commands.Transform[Node, utils.NodeTransformer], module: str):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        num_servers = len([x for x in node.instances.values() if x.server and x.server.status != Status.SHUTDOWN])
        if num_servers and not await utils.yn_question(
                interaction, _("Shutdown all servers on node {} for the installation?").format(node.name),
                ephemeral=ephemeral):
            return
        await interaction.followup.send(
            _("Installing module {module} on node {node}, please wait ...").format(module=module, node=node.name),
            ephemeral=ephemeral)
        rc = await node.handle_module('install', module)
        if rc == 0:
            # use channel.send instead, as the webhook might be outdated
            await interaction.channel.send(
                _("Module {module} installed on node {node}.").format(
                module=module, node=node.name
                )
            )
        else:
            await interaction.channel.send(
                _("Module {module} installation on node {node} failed with code {rc}.").format(
                    module=module, node=node.name, rc=rc
                )
            )

    @dcs.command(name='uninstall', description=_('Uninstall modules from your DCS server'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(module=installed_modules_autocomplete)
    async def _uninstall(self, interaction: discord.Interaction,
                         node: app_commands.Transform[Node, utils.NodeTransformer], module: str):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        num_servers = len([x for x in node.instances.values() if x.server and x.server.status != Status.SHUTDOWN])
        if num_servers and not await utils.yn_question(
                interaction, _("Shutdown all servers on node {} for the uninstallation?").format(node.name),
                ephemeral=ephemeral):
            await interaction.followup.send(_("Aborted."), ephemeral=ephemeral)
            return
        await node.handle_module('uninstall', module)
        await interaction.followup.send(
            _("Module {module} uninstalled on node {node}.").format(module=module, node=node.name), ephemeral=ephemeral)

    @dcs.command(name='info', description=_('Info about your DCS installation'))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def info(self, interaction: discord.Interaction,
                   node: app_commands.Transform[Node, utils.NodeTransformer]):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        modules = await node.get_installed_modules()
        if not modules:
            await interaction.followup.send(_("There are no modules installed on this server."), ephemeral=ephemeral)
            return
        embed = discord.Embed(color=discord.Color.blue())
        embed.description = _("Installed modules on node {}").format(node.name)
        embed.add_field(name=_("Module"), value='\n'.join([f'- {x}' for x in modules]))
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)

    @command(description=_('Download files from your server'))
    @app_commands.guild_only()
    @utils.app_has_roles(['Admin', 'DCS Admin'])
    @app_commands.autocomplete(what=label_autocomplete)
    @app_commands.autocomplete(filename=file_autocomplete)
    async def download(self, interaction: discord.Interaction,
                       server: app_commands.Transform[Server, utils.ServerTransformer],
                       what: str, filename: str) -> None:
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(thinking=True, ephemeral=ephemeral)
        config = next(x for x in self.get_config(server)['downloads'] if x['label'] == what)
        # double-check if that user can really download these files
        if (
                (config.get('discord') and not utils.check_roles(config['discord'], interaction.user)) or
                utils.is_restricted(interaction)
        ):
            raise app_commands.CheckFailure()
        if what == 'Missions':
            base_dir = await server.get_missions_dir()
        else:
            base_dir = utils.format_string(config['directory'], server=server)
        try:
            # make sure nobody injected a wrong path
            utils.sanitize_filename(os.path.abspath(os.path.join(os.path.expandvars(base_dir), filename)),
                                    os.path.expandvars(base_dir))
            path = os.path.join(base_dir, filename)
        except ValueError:
            await self.bot.audit("User attempted a relative file injection!",
                                 user=interaction.user, base_dir=base_dir, file=filename)
            await interaction.followup.send(_("You have been reported for trying to inject a relative path!"))
            return
        # now continue to download
        if filename.endswith('.orig'):
            filename = filename[:-5]
        try:
            file = await server.node.read_file(path)
        except FileNotFoundError:
            self.log.error(f"File {path} not found.")
            await interaction.followup.send(content=_("File {file} not found.").format(file=filename),
                                            ephemeral=True)
            return
        target = config.get('target')
        if target:
            target = target.format(server=server)
        if not filename.endswith('.zip') and not filename.endswith('.miz') and not filename.endswith('.acmi') and \
                len(file) >= DISCORD_FILE_SIZE_LIMIT:
            zip_buffer = BytesIO()
            with ZipFile(zip_buffer, "a", ZIP_DEFLATED, False) as zip_file:
                zip_file.writestr(filename, file)
            file = zip_buffer.getvalue()
            filename += '.zip'
        if not target:
            dm_channel = await interaction.user.create_dm()
            for channel in [dm_channel, interaction.channel]:
                try:
                    await channel.send(file=discord.File(fp=BytesIO(file), filename=os.path.basename(filename)))
                    if channel == dm_channel:
                        await interaction.followup.send(_('File sent as a DM.'), ephemeral=ephemeral)
                    else:
                        await interaction.followup.send(_('Here is your file:'), ephemeral=ephemeral)
                    break
                except discord.HTTPException:
                    continue
            else:
                await interaction.followup.send(_('File too large. You need a higher boost level for your server.'),
                                                ephemeral=ephemeral)
                return
        elif target.startswith('<'):
            channel = self.bot.get_channel(int(target[4:-1]))
            if channel:
                try:
                    await channel.send(file=discord.File(fp=BytesIO(file), filename=os.path.basename(filename)))
                except discord.HTTPException:
                    await interaction.followup.send(_('File too large. You need a higher boost level for your server.'),
                                                    ephemeral=ephemeral)
                if channel != interaction.channel:
                    await interaction.followup.send(_('File sent to the configured channel.'), ephemeral=ephemeral)
                else:
                    await interaction.followup.send(_('Here is your file:'), ephemeral=ephemeral)
            else:
                await interaction.followup.send(_('Channel {} not found, check your admin.yaml!').format(target[4:-1]),
                                                ephemeral=ephemeral)
        else:
            target_file = os.path.join(os.path.expandvars(target), os.path.basename(filename))
            os.makedirs(os.path.dirname(target_file), exist_ok=True)
            async with aiofiles.open(target_file, mode='wb') as outfile:
                await outfile.write(file)
            await interaction.followup.send(_('File copied to the specified location.'), ephemeral=ephemeral)
        await self.bot.audit(f"downloaded {filename}", user=interaction.user, server=server)

    @command(name='prune', description=_('Prune unused data in the database'))
    @app_commands.guild_only()
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(_server=all_servers_autocomplete)
    @app_commands.rename(_server="server")
    async def _prune(self, interaction: discord.Interaction,
                     user: app_commands.Transform[discord.Member | str,  utils.UserTransformer(
                         sel_type=PlayerType.PLAYER)] | None = None,
                     _server: str | None = None):
        ephemeral = utils.get_ephemeral(interaction)
        if not _server and not user:
            embed = discord.Embed(title=_(":warning: Database Prune :warning:"))
            embed.description = _("You are going to delete data from your database. Be advised.\n\n"
                                  "Please select the data to be pruned:")
            view = CleanupView()
            await interaction.response.send_message(embed=embed, view=view, ephemeral=ephemeral)
            try:
                await view.wait()
            finally:
                await interaction.delete_original_response()
            if view.cmd == "cancel":
                await interaction.followup.send(_('Aborted.'), ephemeral=ephemeral)
                return
        elif user and not await utils.yn_question(
                interaction, _("We are going to delete all data of user {}. Are you sure?").format(
                    user.display_name if isinstance(user, discord.Member) else user)):
            await interaction.followup.send(_('Aborted.'), ephemeral=ephemeral)
            return
        elif _server and not await utils.yn_question(
                interaction, _("We are going to delete all data of server {}. Are you sure?").format(_server)):
            await interaction.followup.send(_('Aborted.'), ephemeral=ephemeral)
            return

        async with self.apool.connection() as conn:
            async with conn.cursor() as cursor:
                if user:
                    if isinstance(user, discord.Member):
                        ucid = await self.bot.get_ucid_by_member(user, verified=True)
                        if not ucid:
                            await interaction.followup.send("Member {} is not linked!".format(user.mention))
                            return
                    elif utils.is_ucid(user):
                        ucid = user
                    else:
                        await interaction.followup.send("{} is not a valid UCID!".format(user))
                        return
                    await cursor.execute('DELETE FROM players WHERE ucid = %s', (ucid, ))
                    if isinstance(user, discord.Member):
                        await interaction.followup.send(_("Data of user {} deleted.").format(user.mention))
                    else:
                        await interaction.followup.send(_("Data of UCID {} deleted.").format(ucid))
                    return
                elif _server:
                    await cursor.execute('DELETE FROM servers WHERE server_name = %s', (_server, ))
                    await interaction.followup.send(_("Data of server {} deleted.").format(_server))
                    return
                elif view.what in ['users', 'non-members']:
                    sql = f"""
                        SELECT ucid FROM players 
                        WHERE last_seen < (DATE((now() AT TIME ZONE 'utc')) - interval '{view.age} days')
                    """
                    if view.what == 'non-members':
                        sql += ' AND discord_id = -1'
                    await cursor.execute(sql)
                    ucids = [row[0] async for row in cursor]
                    if not ucids:
                        await interaction.followup.send(_('No players to prune.'), ephemeral=ephemeral)
                        return
                    if not await utils.yn_question(
                            interaction, _("This will delete {} players incl. their stats from the database.\n"
                                           "Are you sure?").format(len(ucids)), ephemeral=ephemeral):
                        return
                    for ucid in ucids:
                        await cursor.execute('DELETE FROM players WHERE ucid = %s', (ucid, ))
                    await interaction.followup.send(f"{len(ucids)} players pruned.", ephemeral=ephemeral)
                elif view.what == 'data':
                    days = int(view.age)
                    if not await utils.yn_question(
                            interaction, _("This will delete all data older than {} days from the database.\n"
                                           "Are you sure?").format(days), ephemeral=ephemeral):
                        return
                    # some plugins need to prune their data based on the provided days
                    for plugin in self.bot.cogs.values():  # type: Plugin
                        await plugin.prune(conn, days)
                    await interaction.followup.send(_("All data older than {} days pruned.").format(days),
                                                    ephemeral=ephemeral)
        await self.bot.audit(f'pruned the database', user=interaction.user)

    node_group = Group(name="node", description=_("Commands to manage your nodes"))

    async def _healthcheck_report(self, node_name: str | None) -> tuple[discord.Embed, Any]:
        """The report embed for this installation (with the Discord section), or for one node."""
        findings = await healthchecks.gather(
            self.node, node_name, extra_pools=self._local_extra_pools(),
            suggested_executor_threads=_suggested_executor_threads())
        extra: list = []
        view = None
        ruler = None
        if node_name:
            title = _("Healthcheck for node {node}").format(node=node_name)
        else:
            title = _("Healthcheck for this installation")
            # the Discord server's own checks travel with the install-wide form and nowhere else
            extra, view = healthchecks.discord_section(self.bot)
            ruler = _("Discord")
        return healthchecks.build_embed(title, findings, extra=extra, extra_ruler=ruler), view

    @staticmethod
    def _local_extra_pools() -> tuple[str, ...]:
        """The pools only THIS process holds: the webservice keeps one of its own."""
        try:
            from services.webservice import db_pool

            return (db_pool.POOL_NAME,) if db_pool.pool() is not None else ()
        except Exception:  # noqa: BLE001 - no webservice in this process is the normal case
            return ()

    @command(name='healthcheck', description=_("Check this installation's configuration"))
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def healthcheck(self, interaction: discord.Interaction):
        if not self.bot.member.guild_permissions.administrator:
            await interaction.response.send_message(
                _("Please give the bot __temporary__ administrative permissions in this "
                  "Discord server to run this command."), ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        embed, view = await self._healthcheck_report(None)
        await interaction.followup.send(embed=embed, view=view or MISSING, ephemeral=True)
        if view:
            await view.wait()

    @node_group.command(name='healthcheck', description=_("Check one node's configuration"))
    @app_commands.guild_only()
    @utils.app_has_role('Admin')
    async def healthcheck_node(self, interaction: discord.Interaction,
                               node: app_commands.Transform[Node, utils.NodeTransformer] | None = None):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(thinking=True, ephemeral=ephemeral)
        embed, _view = await self._healthcheck_report(node.name if node else self.node.name)
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)

    @node_group.command(description=_('Statistics of your nodes'))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def statistics(self, interaction: discord.Interaction,
                         node: app_commands.Transform[Node, utils.NodeTransformer] | None = None,
                         period: Literal['Hour', 'Day', 'Week', 'Month'] | None = 'Hour'):
        report = PaginationReport(interaction, self.plugin_name, 'nodestats.json')
        if not node:
            node = self.node
        await report.render(node=node.name, period=period)

    @node_group.command(name='list', description=_('Status of all nodes'))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def _list(self, interaction: discord.Interaction):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        embed = discord.Embed(title=_("DCSServerBot Cluster Overview"), color=discord.Color.blue())
        for name, node in self.node.all_nodes.items():
            # ignore inactive nodes
            if not node:
                continue

            names = []
            instances = []
            status = []
            for server in [x for x in self.bot.servers.values() if x.node.name == node.name]:
                instances.append(server.instance.name)
                names.append(server.name)
                status.append(server.status.name)
            if names:
                # print the master in bold
                title = f"**[{name}]**" if name == self.node.name else f"[{name}]"
                if await node.upgrade_pending():
                    embed.set_footer(text=_("🆕 Update available"))
                    title += " 🆕"

                embed.add_field(name="▬" * 32, value=title, inline=False)
                embed.add_field(name=_("Instance"), value='\n'.join(instances))
                embed.add_field(name=_("Server"), value='\n'.join(names))
                embed.add_field(name=_("Status"), value='\n'.join(status))
            else:
                embed.add_field(name="▬" * 32, value=f"_[{name}]_", inline=False)
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)

    async def run_on_nodes(self, interaction: discord.Interaction, method: str, node: Node | None = None,
                           ephemeral: bool | None = True, confirm: bool = True):
        if not node:
            question = _("Are you sure you want to proceed?")
            message = _("This will {} **all** nodes.").format(_(method))
        else:
            question = _("Are you sure you want to {} node `{}`?").format(_(method), node.name)
            message = None
        embed = discord.Embed(color=discord.Color.red())
        embed.description = message
        embed.set_thumbnail(
            url="https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/warning.png?raw=true")
        # ``confirm=False``: the caller asked its own question and it covered this step too — the
        # upgrade's major-version guard asks ONCE for the offline step and the upgrade together.
        if confirm and not await utils.yn_question(interaction, question=question, embed=embed,
                                                   ephemeral=ephemeral):
            await interaction.followup.send(_('Aborted.'), ephemeral=ephemeral)
            return
        if method != 'upgrade' or node:
            for n in await self.node.get_active_nodes():
                if not node or n == node.name:
                    await self.bus.send_to_node({
                        "command": "rpc",
                        "object": "Node",
                        "method": method
                    }, node=n)
                    await interaction.followup.send(_('Node {node} - {method} sent.').format(node=n, method=_(method)),
                                                    ephemeral=ephemeral)
        if not node or node.name == self.node.name:
            await interaction.followup.send(
                (_("All nodes are") if not node else _("Master is")) + _(' going to {} **NOW**.').format(_(method)),
                ephemeral=ephemeral)
            if method == 'shutdown':
                await self.node.shutdown()
            elif method == 'upgrade':
                await self.node.upgrade()
            elif method == 'restart':
                await self.node.restart()

    async def _confirm_node_operation(self, interaction: discord.Interaction, verb: str,
                                      node: Node | None, *, ephemeral: bool) -> bool:
        """Ask the one question a node lifecycle command asks, and say when the answer is no.

        ``verb`` is the operation's own word (``shutdown`` / ``restart`` / ``upgrade``); with no
        *node* the question covers the whole cluster and the embedding says what that means.
        """
        if not node:
            question = _("Are you sure you want to proceed?")
            message = _("This will {} **all** nodes.").format(_(verb))
        else:
            question = _("Are you sure you want to {} node `{}`?").format(_(verb), node.name)
            message = None
        embed = discord.Embed(color=discord.Color.red())
        embed.description = message
        embed.set_thumbnail(
            url="https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/warning.png?raw=true")
        if await utils.yn_question(interaction, question=question, embed=embed, ephemeral=ephemeral):
            return True
        await interaction.followup.send(_('Aborted.'), ephemeral=ephemeral)
        return False

    @node_group.command(description=_('Shuts a specific node down'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    @app_commands.describe(force=_('Shut down even while a DCS update is running'))
    async def shutdown(self, interaction: discord.Interaction,
                       node: app_commands.Transform[Node, utils.NodeTransformer] | None = None,
                       force: bool | None = False):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        if not await self._confirm_node_operation(interaction, "shutdown", node, ephemeral=ephemeral):
            return
        await self._power_nodes(interaction, "shutdown_node", node, ephemeral=ephemeral,
                                force=bool(force))

    @node_group.command(description=_('Restarts a specific node'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    @app_commands.describe(force=_('Restart even while a DCS update is running'))
    async def restart(self, interaction: discord.Interaction,
                      node: app_commands.Transform[Node, utils.NodeTransformer] | None = None,
                      force: bool | None = False):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        if not await self._confirm_node_operation(interaction, "restart", node, ephemeral=ephemeral):
            return
        await self._power_nodes(interaction, "restart_node", node, ephemeral=ephemeral,
                                force=bool(force))

    async def _power_targets(self, node: Node | None) -> list[str]:
        """The node names a power command with no explicit node covers — each ONCE.

        Every active node of the cluster plus this one. The old ``/node offline`` walked
        ``all_nodes.values()`` and then called the master AGAIN (and would have raised on an inactive
        node, whose value is ``None``); reading the same source ``/node online`` used keeps one
        behaviour and no duplicates.
        """
        if node:
            return [node.name]
        names = list(await self.node.get_active_nodes())
        if self.node.name not in names:
            names.append(self.node.name)
        return names

    async def _power_nodes(self, interaction: discord.Interaction, qualname: str, node: Node | None, *,
                           ephemeral: bool, **params):
        """Run ONE node power action on every target node — the Discord arm of the seam.

        ``/node offline`` and ``/node online`` are THIN wrappers over the SAME action functions the
        console calls (``plugins/admin/actions.py``), so one word has one implementation on every
        transport. The ACTION writes the audit entry itself — one per attempt — so nothing here does.

        The targets run CONCURRENTLY. Each action touches only its own node, and each node's action is
        its popup chain — minutes. One after another makes the operator wait for the SUM of the nodes
        when the real cost is the SLOWEST one. The seam allows it: ``call_action``'s in-flight guard is
        keyed per target, so ``node:DE`` and ``node:US`` may run together while a second call against
        the SAME node is still refused. A node that fails is reported and does not hold up the others,
        which the serial loop could not promise — its exception ended the fan-out.
        """
        ctx = ActionContext.from_interaction(interaction)

        async def run(name: str) -> None:
            try:
                result = await call_action(qualname, ctx, node_name=name, **params)
                message = result.message
            except Exception as ex:          # one action's bug must not hide the other nodes' outcome
                self.log.exception(ex)
                message = _("Node {}: the action failed - {}").format(name, ex)
            await interaction.followup.send(message, ephemeral=ephemeral)

        await asyncio.gather(*(run(name) for name in await self._power_targets(node)))

    @node_group.command(description=_('Takes all servers on a node out of service'))
    @app_commands.guild_only()
    @utils.app_has_role('Admin')
    @app_commands.describe(maintenance=_('Also mark the servers as maintenance (default: on)'))
    async def offline(self, interaction: discord.Interaction,
                      node: app_commands.Transform[Node, utils.NodeTransformer] | None,
                      maintenance: bool | None = True):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral, thinking=True)

        # The question is about the OPERATION, not about the flag. Taking servers down is destructive with
        # or without maintenance, so asking only when the flag is set left `maintenance:false` — the run
        # that stops servers without marking them — with no confirmation at all. The console's design says
        # the same thing from the other side ("offline confirms, online does not"), so this is the Discord
        # arm agreeing with it rather than a second opinion.
        question = _("Are you sure you want to proceed?")
        if not node:
            message = (_("This will shutdown **all** servers on **all** nodes and set them to maintenance.")
                       if maintenance else
                       _("This will shutdown **all** servers on **all** nodes, leaving their maintenance "
                         "flags untouched."))
        else:
            message = (_("This will shutdown **all** servers on node `{}` and set them to maintenance.").format(node.name)
                       if maintenance else
                       _("This will shutdown **all** servers on node `{}`, leaving their maintenance flags "
                         "untouched.").format(node.name))
        embed = discord.Embed(color=discord.Color.red())
        embed.description = message
        embed.set_thumbnail(
            url="https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/warning.png?raw=true")
        if not await utils.yn_question(interaction, question=question, embed=embed, ephemeral=ephemeral):
            await interaction.followup.send(_('Aborted.'), ephemeral=ephemeral)
            return

        await self._power_nodes(interaction, "take_node_offline", node, ephemeral=ephemeral,
                                maintenance=bool(maintenance))

    @node_group.command(description=_('Brings all servers on a node back online'))
    @app_commands.guild_only()
    @utils.app_has_role('Admin')
    @app_commands.describe(maintenance=_('Clear the maintenance flag on every server on the node, even '
                                         'flags set by hand (forced clear). Omit to clear only the flags '
                                         'the last offline set'))
    async def online(self, interaction: discord.Interaction,
                     node: app_commands.Transform[Node, utils.NodeTransformer] | None,
                     maintenance: bool | None = None):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral, thinking=True)

        if maintenance:
            # "Bring them back but leave them in maintenance" is not an operation, and silently
            # ignoring the argument would read as if it did something.
            await interaction.followup.send(
                _("`maintenance:true` is not an option of `/node online`: omit it to clear only the "
                  "flags the last `offline` set, or use `maintenance:false` to clear every flag on "
                  "the node."), ephemeral=ephemeral)
            return

        if maintenance is False:
            question = _("Are you sure you want to proceed?")
            if not node:
                message = _("This will clear the maintenance flag on **every** server on **all** "
                            "nodes — including flags set by hand — and the scheduler will start "
                            "every server that is down.")
            else:
                message = _("This will clear the maintenance flag on **every** server on node `{}` — "
                            "including flags set by hand — and the scheduler will start every server "
                            "that is down.").format(node.name)
            embed = discord.Embed(color=discord.Color.red())
            embed.description = message
            embed.set_thumbnail(
                url="https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/warning.png?raw=true")
            if not await utils.yn_question(interaction, question=question, embed=embed, ephemeral=ephemeral):
                await interaction.followup.send(_('Aborted.'), ephemeral=ephemeral)
                return

        await self._power_nodes(interaction, "bring_node_online", node, ephemeral=ephemeral,
                                clear_all=maintenance is False)

    @node_group.command(description=_('Upgrade DCSServerBot'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    @app_commands.describe(force=_('Upgrade even while a DCS update is running'))
    async def upgrade(self, interaction: discord.Interaction,
                      node: app_commands.Transform[Node, utils.NodeTransformer] | None = None,
                      force: bool | None = False):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        if not node:
            node = self.node
            cluster = True
        else:
            cluster = False
        if not await node.upgrade_pending():
            await interaction.followup.send(_("There is no upgrade available for ") +
                                            (_("your cluster") if cluster else _("node {}").format(node.name)),
                                            ephemeral=ephemeral)
            return
        # ONE question per upgrade, and never none: whoever asks first, asks. An agent-node upgrade asks its
        # own (it is the surprising one), the major path asks its own (the offline step and the upgrade are
        # one operation), and anything else asks the shared node-lifecycle question. Asking it
        # unconditionally — as ``confirm=False`` once did — is what silently removed the confirmation
        # from a plain upgrade.
        asked = False
        if node and not node.master:
            asked = True
            if not await utils.yn_question(
                    interaction, _("You are trying to upgrade an agent node in a cluster. Are you really sure?"),
                    ephemeral=ephemeral):
                await interaction.followup.send(_('Aborted'), ephemeral=ephemeral)
                return
        # A MAJOR upgrade moves the bot's version, and a DCS server only talks to a bot whose hook
        # version it carries — so DCS has to be down on every node that updates, or the servers come
        # back speaking the old hook. ONE question covers both halves (taking them offline, then the
        # upgrade): asking again for the upgrade would be two questions for one operation. The
        # action refuses a major upgrade with servers in service as well, and that is the backstop if
        # the version check cannot be read here.
        targets = None if cluster else node
        checker = self.node if targets is None else targets
        try:
            is_major = bool(await checker.upgrade_is_major())
        except Exception as ex:
            self.log.warning("Could not check %s for a major upgrade: %s", checker.name, ex)
            is_major = False
        if is_major:
            running = sum(1 for server in self.bot.servers.values()
                          if (targets is None or server.node.name == targets.name)
                          and ServerMaintenanceManager.in_service(server))
            if running:
                asked = True
                if not await utils.yn_question(
                        interaction,
                        _("This is a MAJOR upgrade and {} server(s) are in service. They will be taken "
                          "offline first — DCS has to be down while the bot updates, or the servers come "
                          "back on the old hook version — and stay in maintenance until you bring them back "
                          "with `/node online <node> maintenance:false`. Proceed?").format(running),
                        ephemeral=ephemeral):
                    await interaction.followup.send(_('Aborted'), ephemeral=ephemeral)
                    return
                await self._power_nodes(interaction, "take_node_offline", targets, ephemeral=ephemeral,
                                        maintenance=True)
        # A CLUSTER upgrade runs on the master: its ``Node.upgrade()`` sets the cluster's
        # ``update_pending`` flag, and every agent upgrades itself from that flag. So the fan-out is
        # the master alone here, which is what ``node`` holds once the cluster branch above ran.
        if not asked and not await self._confirm_node_operation(
                interaction, "upgrade", None if cluster else node, ephemeral=ephemeral):
            return
        await self._power_nodes(interaction, "upgrade_node", node, ephemeral=ephemeral,
                                force=bool(force))

    @node_group.command(description=_('Run a shell command on a node'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    async def shell(self, interaction: discord.Interaction,
                    node: app_commands.Transform[Node, utils.NodeTransformer],
                    cmd: str, timeout: app_commands.Range[int, 10, 300] = 60):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        try:
            await self.bot.audit(f"ran a shell command:\n```cmd\n{cmd}\n```", user=interaction.user)
            stdout, stderr = await node.shell_command(cmd, timeout)
            embed = discord.Embed(colour=discord.Color.blue())
            if stdout:
                embed.description = "```" + stdout[:4090] + "```"
            if stderr:
                embed.set_footer(text=stderr[:2048])
            if not stdout and not stderr:
                embed.description = _("```Command executed.```")
            await interaction.followup.send(embed=embed)
        except (TimeoutError, asyncio.TimeoutError):
            await interaction.followup.send(_("Timeout during shell command."))

    @node_group.command(description=_("Add/create an instance\n"))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(name=utils.InstanceTransformer(unused=True).autocomplete)
    @app_commands.describe(name=_("Either select an existing instance or enter the name of a new one"))
    @app_commands.describe(template=_("Take this instance configuration as a reference"))
    async def add_instance(self, interaction: discord.Interaction,
                           node: app_commands.Transform[Node, utils.NodeTransformer], name: str,
                           template: app_commands.Transform[Instance, utils.InstanceTransformer] | None = None):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        instance = await node.add_instance(name, template=template.name if template else "")
        if instance:
            await self.bot.audit(f"added instance {instance.name} to node {node.name}.", user=interaction.user)
            server: Server = instance.server
            view = ServerConfigView(self.bot, server, admin=True)
            embed = discord.Embed(title=_("Instance \"{}\" created.\n"
                                          "Do you want to configure a server for this instance?").format(name),
                                  color=discord.Color.blue())
            try:
                await interaction.followup.send(embed=embed, view=view, ephemeral=ephemeral)
            except Exception as ex:
                self.log.exception(ex)
            if not await view.wait() and not view.cancelled:
                channels = {
                    "status": server.locals.get('channels', {}).get('status', -1),
                    "chat": server.locals.get('channels', {}).get('chat', -1)
                }
                if not self.bot.locals.get('channels', {}).get('admin'):
                    channels['admin'] = server.locals.get('channels', {}).get('admin', -1)
                await server.update_channels(channels)
                server.status = Status.SHUTDOWN
                await interaction.followup.send(
                    _("Server {server} assigned to instance {instance}.").format(server=server.name,
                                                                                 instance=instance.name),
                    ephemeral=ephemeral)
                await interaction.followup.send(_("""
Instance {instance} added to node {node}.
Please make sure you forward the following ports:
```
- DCS Port:    {dcs_port}
- WebGUI Port: {webgui_port}
```
                """).format(instance=name, node=node.name, dcs_port=repr(instance.dcs_port),
                            webgui_port=repr(instance.webgui_port)), ephemeral=ephemeral)
            else:
                await instance.server.unlink()
                await interaction.followup.send(
                    _("Instance {} created blank with no server assigned.").format(instance.name), ephemeral=ephemeral)
        else:
            await interaction.followup.send(
                _("Instance {instance} could not be added to node {node}, see log.").format(instance=name,
                                                                                            node=node.name),
                ephemeral=ephemeral)

    @node_group.command(description=_("Delete an instance\n"))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    async def delete_instance(self, interaction: discord.Interaction,
                              node: app_commands.Transform[Node, utils.NodeTransformer],
                              instance: app_commands.Transform[Instance, utils.InstanceTransformer]):
        ephemeral = utils.get_ephemeral(interaction)
        if instance.server:
            message = _("The instance is in use by server \"{}\".\nDo you really want to delete it?").format(
                instance.server.name)
        else:
            message = _("Do you really want to delete instance {}?").format(instance.name)
        if not await utils.yn_question(interaction, message, ephemeral=ephemeral):
            await interaction.followup.send(_("Aborted."), ephemeral=ephemeral)
            return
        if instance.server and instance.server.status in [Status.STOPPED, Status.RUNNING, Status.PAUSED]:
            await instance.server.shutdown(force=True)

        # uninstall mods
        mod_manager: ModManagerService = ServiceRegistry.get(ModManagerService)
        if mod_manager and mod_manager.is_running() and instance.server:
            for folder, package, version in await get_installed_mods(mod_manager, server=instance.server):
                await mod_manager.uninstall_package(instance.server, folder, package, version)

        remove_files = await utils.yn_question(
            interaction, _("Do you want to remove the directory\n{}?").format(instance.home), ephemeral=ephemeral)
        try:
            await node.delete_instance(instance, remove_files)
            await interaction.followup.send(
                _("Instance {instance} removed from node {node}.").format(instance=instance.name,
                                                                          node=node.name), ephemeral=ephemeral)
            await self.bot.audit(f"removed instance {instance.name} from node {node.name}.", user=interaction.user)
        except PermissionError:
            await interaction.followup.send(
                _("Instance {} could not be deleted, because the directory is in use.").format(instance.name),
                ephemeral=ephemeral)

    @node_group.command(description=_("Rename an instance\n"))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    async def rename_instance(self, interaction: discord.Interaction,
                              node: app_commands.Transform[Node, utils.NodeTransformer],
                              instance: app_commands.Transform[Instance, utils.InstanceTransformer], new_name: str):
        ephemeral = utils.get_ephemeral(interaction)
        if instance.server and instance.server.status in [Status.STOPPED, Status.RUNNING, Status.PAUSED]:
            await interaction.response.send_message(
                _("Server {} has to be shut down before renaming the instance!").format(instance.server.name),
                ephemeral=ephemeral)
            return
        if not await utils.yn_question(interaction,
                                       _("Do you really want to rename instance {}?").format(instance.name),
                                       ephemeral=ephemeral):
            await interaction.followup.send(_('Aborted.'), ephemeral=ephemeral)
            return
        old_name = instance.name
        msg = await interaction.followup.send(
            _("Renaming instance {} to {}. This will take a bit, standby ...").format(old_name, new_name)
        )
        try:
            await node.rename_instance(instance, new_name)
            await msg.edit(content=_("Instance {old_name} renamed to {new_name}.").format(
                old_name=old_name, new_name=instance.name)
            )
            await self.bot.audit(f"renamed instance {old_name} to {instance.name}.", user=interaction.user)
        except PermissionError:
            await msg.edit(
                content=_("Instance {} could not be renamed, because the directory is in use.").format(old_name)
            )
        except FileExistsError:
            await msg.edit(
                content=_("Instance {} could not be renamed, because the directory already exist.").format(old_name)
            )
        except Exception as ex:
            await msg.edit(
                content=_("Instance {} could not be renamed: {}.").format(old_name, ex)
            )
            self.log.exception(ex)

    @node_group.command(description=_("Shows CPU topology"))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    async def cpuinfo(self, interaction: discord.Interaction,
                      node: app_commands.Transform[Node, utils.NodeTransformer],
                      used: bool = True, export: bool = False):
        await interaction.response.defer()
        data = await node.get_cpu_info(used, export)
        if export:
            await interaction.followup.send(file=discord.File(fp=BytesIO(json.dumps(data, indent=2).encode('utf-8')),
                                                              filename=f'{node.name}_topology.json'))
        else:
            await interaction.followup.send(file=discord.File(fp=BytesIO(data), filename='cpuinfo.png'))

    @node_group.command(description=_("Make a node master"))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    async def master(self, interaction: discord.Interaction,
                     node: app_commands.Transform[Node, utils.NodeTransformer] | None = None):
        if not node:
            if self.node.master:
                master = self.node
            else:
                master = next(x for x in self.node.all_nodes.values() if x.master)
            await interaction.response.send_message(_("Node {} is the current master.").format(master.name))
            return

        if node.master:
            await interaction.response.send_message(_("Node {} is master already").format(node.name))
            return

        for node in self.node.all_nodes.values():
            if node.locals.get('preferred_master'):
                await interaction.response.send_message(
                    _("Cannot change master, node {} has preferred master set.").format(node.name))
                return

        await interaction.response.defer()
        async with self.node.cpool.connection() as conn:
            await conn.execute("UPDATE cluster SET takeover_requested_by = %s WHERE guild_id = %s",
                               (node.name, node.guild_id))
        await interaction.followup.send(_("Requested master for node {}.").format(node.name))

    plug = Group(name="plugin", description=_("Commands to manage your DCSServerBot plugins"))

    @plug.command(name='install', description=_("Install Plugin"))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @app_commands.autocomplete(plugin=installable_plugins)
    @utils.app_has_role('Admin')
    async def _install(self, interaction: discord.Interaction, plugin: str):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        if not await self.node.install_plugin(plugin):
            await interaction.followup.send(
                _("Plugin {} could not be installed, check the log for details.").format(plugin), ephemeral=ephemeral)
            return
        message = _("Plugin {} installed.").format(plugin)
        if os.path.exists(os.path.join('plugins', plugin.lower(), 'lua')):
            message += _('\nPlease restart your DCS servers to apply the change.')
        await interaction.followup.send(message, ephemeral=ephemeral)

    @plug.command(name='uninstall', description=_("Uninstall Plugin"))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @app_commands.autocomplete(plugin=uninstallable_plugins)
    @utils.app_has_role('Admin')
    async def _uninstall(self, interaction: discord.Interaction, plugin: str):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        if not await self.node.uninstall_plugin(plugin):
            await interaction.followup.send(
                _("Plugin {} could not be uninstalled, check the log for details.").format(plugin),
                ephemeral=ephemeral)
            return
        await interaction.followup.send(
            _("Plugin {} uninstalled. Please restart your DCS servers to apply the change!").format(plugin),
            ephemeral=ephemeral)

    @plug.command(description=_('Reload Plugin'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(plugin=plugins_autocomplete)
    async def reload(self, interaction: discord.Interaction, plugin: str | None):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        if plugin:
            if await self.bot.reload(plugin):
                await interaction.followup.send(_('Plugin {} reloaded.').format(plugin), ephemeral=ephemeral)
            else:
                await interaction.followup.send(
                    _('Plugin {} could not be reloaded, check the log for details.').format(plugin),
                    ephemeral=ephemeral)
        else:
            if await self.bot.reload():
                await interaction.followup.send(_('All plugins reloaded.'), ephemeral=ephemeral)
            else:
                await interaction.followup.send(
                    _('One or more plugins could not be reloaded, check the log for details.'), ephemeral=ephemeral)
        # for server in self.bot.servers.values():
        #    if server.status == Status.STOPPED:
        #        await server.send_to_dcs({"command": "reloadScripts"})

    @plug.command(description=_('Stop Plugin'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(plugin=uninstallable_plugins)
    async def stop(self, interaction: discord.Interaction, plugin: str | None):
        ephemeral = utils.get_ephemeral(interaction)
        if plugin not in [x.lower() for x in self.bot.cogs.keys()]:
            await interaction.response.send_message(_('Plugin {} is not running.').format(plugin), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=ephemeral)
        if await self.bot.unload_plugin(plugin):
            await interaction.followup.send(_('Plugin {} stopped.').format(plugin), ephemeral=ephemeral)
        else:
            await interaction.followup.send(
                _('Plugin {} could not be stopped, check the log for details.').format(plugin),
                ephemeral=ephemeral)

    @plug.command(description=_('Start Plugin'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(plugin=uninstallable_plugins)
    async def start(self, interaction: discord.Interaction, plugin: str | None):
        ephemeral = utils.get_ephemeral(interaction)
        if plugin in [x.lower() for x in self.bot.cogs.keys()]:
            await interaction.response.send_message(_('Plugin {} is already started.').format(plugin), ephemeral=True)
            return
        elif not plugin:
            await interaction.response.send_message(_("You need to provide a supported plugin."))
            return

        await interaction.response.defer(ephemeral=ephemeral)
        if await self.bot.load_plugin(plugin):
            await interaction.followup.send(_('Plugin {} started.').format(plugin), ephemeral=ephemeral)
        else:
            await interaction.followup.send(
                _('Plugin {} could not be started, check the log for details.').format(plugin),
                ephemeral=ephemeral)

    ext = Group(name="extension", description=_("Commands to manage your DCSServerBot extensions"))

    async def _configure_extension(self, interaction: discord.Interaction, server: Server, extension: str) -> dict | None:
        ephemeral = utils.get_ephemeral(interaction)
        await server.init_extensions()
        ext_cls = utils.str_to_class(f'extensions.{extension.lower()}.extension.{extension}')

        modals = {}
        # read the old extension values if there are any
        ext = await server.config_extension(extension)
        config = ext.copy()
        if getattr(ext_cls, 'NODE_CONFIG_DICT', None):
            # ask the user to configure the extension
            modals['Node'] = utils.ConfigModal(
                title=f'Configure {extension} Extension',
                config=ext_cls.NODE_CONFIG_DICT,
                old_values=ext.get('Node', {}),
                ephemeral=ephemeral
            )
        if getattr(ext_cls, 'CONFIG_DICT', None):
            # ask the user to configure the extension
            modals['Instance'] = utils.ConfigModal(
                title=f'Configure {extension} Extension',
                config=ext_cls.CONFIG_DICT,
                old_values=ext.get('Instance', {}),
                ephemeral=ephemeral
            )

        if len(modals) == 1:
            modal = list(modals.values())[0]
            await interaction.response.send_modal(modal)
            if await modal.wait():
                return None
            config = {"Instance": modal.value}
        elif len(modals) == 2:
            view = ConfigView(title=_("{} Configuration").format(extension), config=modals)
            embed = view.render()
            try:
                await interaction.response.send_message(embed=embed, view=view, ephemeral=ephemeral)
                if await view.wait():
                    return None
                config = view.retval
            finally:
                await interaction.delete_original_response()
        else:
            await interaction.response.defer(ephemeral=ephemeral)

        return config

    @ext.command(description=_('Enable Extension'))
    @app_commands.guild_only()
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(extension=disabled_extensions_autocomplete)
    async def enable(
            self,
            interaction: discord.Interaction,
            server: app_commands.Transform[Server, utils.ServerTransformer],
            extension: str
    ) -> None:
        ephemeral = utils.get_ephemeral(interaction)
        try:
            config = await self._configure_extension(interaction, server, extension)
        except ModuleNotFoundError:
            await interaction.response.send_message(
                f'Extension "{extension}" not found. Please check the spelling and try again.',
                ephemeral=ephemeral
            )
            return

        if config is None:
            await interaction.followup.send(_('Aborted.'), ephemeral=True)
            return

        msg = await interaction.followup.send(_("Enabling extension {}...").format(extension), ephemeral=ephemeral)
        # The modal's answer travels as the action's config: it decides which values the extension
        # starts with. The ACTION enables, words the outcome and writes the trail.
        result = await call_action("enable_extension", ActionContext.from_interaction(interaction),
                                   server_name=server.name, extension=extension, config=config)
        await msg.edit(content=result.message)

    @ext.command(description=_('Disable Extension'))
    @app_commands.guild_only()
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(extension=enabled_extensions_autocomplete)
    async def disable(
            self,
            interaction: discord.Interaction,
            server: app_commands.Transform[Server, utils.ServerTransformer],
            extension: str
    ) -> None:
        ephemeral = utils.get_ephemeral(interaction)

        await server.init_extensions()
        await interaction.response.send_message(
            _("Disabling extension {}...").format(extension),
            ephemeral=ephemeral
        )
        msg = await interaction.original_response()

        result = await call_action("disable_extension", ActionContext.from_interaction(interaction),
                                   server_name=server.name, extension=extension)
        await msg.edit(content=result.message)

    @ext.command(description=_('List Extensions'))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def list(
            self, interaction: discord.Interaction,
            server: app_commands.Transform[Server, utils.ServerTransformer]
    ):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        await server.init_extensions()
        extensions = await server.render_extensions()
        embed = discord.Embed(colour=discord.Colour.blue())
        embed.description = _("Enabled extensions on server {}").format(server.display_name)
        for ext in extensions:
            embed.add_field(name=ext['name'], value=ext.get('version', 'n/a'))
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)

    @ext.command(name="update", description=_('Update Extension'))
    @app_commands.guild_only()
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(extension=enabled_extensions_autocomplete)
    async def ext_update(
            self,
            interaction: discord.Interaction,
            server: app_commands.Transform[Server, utils.ServerTransformer],
            extension: str
    ) -> None:
        ephemeral = utils.get_ephemeral(interaction)

        try:
            ext_cls = utils.str_to_class(f'extensions.{extension.lower()}.extension.{extension}')
        except ModuleNotFoundError:
            await interaction.response.send_message(
                f'Extension "{extension}" not found. Please check the spelling and try again.',
                ephemeral=ephemeral
            )
            return

        if not issubclass(ext_cls, InstallableExtension):
            await interaction.response.send_message(
                _("Extension {} can not be updated.").format(extension),
                ephemeral=ephemeral
            )
            return

        await server.init_extensions()
        await interaction.response.send_message(
            _("Updating extension {}...").format(extension),
            ephemeral=ephemeral
        )
        msg = await interaction.original_response()
        try:
            version = await server.run_on_extension(extension, 'update_available')
            if version:
                if await server.run_on_extension(extension, 'update', version=version):
                    await msg.edit(content=_("Extension {} updated.").format(extension))
                else:
                    await msg.edit(content=_("Extension {} not updated, check logfile.").format(extension))
            else:
                await msg.edit(content=_("Extension {} is already up to date.").format(extension))
        except InstallException as ex:
            await msg.edit(content=_("Failed to update extension:\n{}").format(str(ex)))

    @ext.command(description=_('Repair Extension'))
    @app_commands.guild_only()
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(extension=enabled_extensions_autocomplete)
    async def repair(
            self,
            interaction: discord.Interaction,
            server: app_commands.Transform[Server, utils.ServerTransformer],
            extension: str
    ) -> None:
        ephemeral = utils.get_ephemeral(interaction)

        try:
            ext_cls = utils.str_to_class(f'extensions.{extension.lower()}.extension.{extension}')
        except ModuleNotFoundError:
            await interaction.response.send_message(
                f'Extension "{extension}" not found. Please check the spelling and try again.',
                ephemeral=ephemeral
            )
            return

        if not issubclass(ext_cls, InstallableExtension):
            await interaction.response.send_message(
                _("Extension {} can not be repaired.").format(extension),
                ephemeral=ephemeral
            )
            return

        await server.init_extensions()
        await interaction.response.send_message(
            _("Reparing extension {}...").format(extension),
            ephemeral=ephemeral
        )
        msg = await interaction.original_response()
        try:
            if await server.run_on_extension(extension, 'repair'):
                await msg.edit(content=_("Extension {} repaired.").format(extension))
            else:
                await msg.edit(content=_("Extension {} not repaired, check logfile.").format(extension))
        except InstallException as ex:
            await msg.edit(content=_("Failed to repair extension:\n{}").format(str(ex)))

    @ext.command(description=_('Configure Extension'))
    @app_commands.guild_only()
    @utils.app_has_role('Admin')
    @app_commands.autocomplete(extension=enabled_extensions_autocomplete)
    async def configure(
            self,
            interaction: discord.Interaction,
            server: app_commands.Transform[Server, utils.ServerTransformer],
            extension: str
    ) -> None:
        ephemeral = utils.get_ephemeral(interaction)
        try:
            config = await self._configure_extension(interaction, server, extension)
        except ModuleNotFoundError:
            await interaction.response.send_message(
                f'Extension "{extension}" not found. Please check the spelling and try again.',
                ephemeral=ephemeral
            )
            return

        if config:
            await server.config_extension(extension, config)
            await interaction.followup.send(_("Extension {} configured.").format(extension), ephemeral=ephemeral)
        elif config is not None:
            await interaction.followup.send(
                _("No configuration available for extension {}").format(extension), ephemeral=ephemeral)
        else:
            await interaction.followup.send(_("Aborted."), ephemeral=True)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # ignore bot messages or messages that do not contain YAML attachments
        if message.author.bot or not message.attachments or not message.attachments[0].filename.endswith('.yaml'):
            return

        if not isinstance(message.author, discord.Member):
            member = await self.bot.get_member(message.author.id)
            if not member:
                return
            # this is quite a hack honestly, but it works
            message.author = member

        # read the default config if there is any
        config = self.get_config().get('uploads', {})
        # check if upload is enabled
        if not config.get('enabled', True) or (
                self.node.locals.get('restrict_commands', False) and (
                    self.node.locals.get('restrict_owner', False) or message.author.id != self.bot.owner_id#
                )
        ):
            return

        # check if the user has the correct role to upload, defaults to Admin
        if not utils.check_roles(config.get('discord', self.bot.roles['Admin']), message.author):
            return

        # check if the upload happens in the server's admin-channel or a DM
        server = await ServerUploadHandler.get_server(message)
        if not server:
            return

        att = message.attachments[0]
        name = att.filename[:-5]
        if name in ['main', 'nodes', 'servers'] or name.startswith('presets'):
            target_path = self.node.config_dir
            schema_path = os.path.join('schemas', name)
            plugin = False
        elif name in ['backup', 'bot']:
            target_path = os.path.join(self.node.config_dir, 'services')
            schema_path = os.path.join('services', name[:-4], 'schemas', name[:-4] + '_schema.yaml')
            plugin = False
        elif name in self.node.plugins:
            target_path = os.path.join(self.node.config_dir, 'plugins')
            schema_path = os.path.join('plugins', name[:-4], 'schemas', name[:-4] + '_schema.yaml')
            plugin = True
        else:
            return

        target_file = os.path.join(target_path, att.filename)
        # TODO: schema validation
        rc = await server.node.write_file(target_file, att.url, True)
        if rc != UploadStatus.OK:
            if rc == UploadStatus.WRITE_ERROR:
                await message.channel.send(_('Error while uploading file to node {}!').format(server.node.name))
                return
            elif rc == UploadStatus.READ_ERROR:
                await message.channel.send(_('Error while reading file from discord.'))
        if plugin:
            await self.bot.reload(name)
            await message.channel.send(_("Plugin {} re-loaded.").format(name.title()))
        else:
            await message.channel.send(
                _('To apply the new config by restarting a node or the whole cluster, use {}').format(
                    (await utils.get_command(self.bot, group=self.node_group.name, name=self.restart.name)).mention
                )
            )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        self.bot.log.debug(f'Member {member.display_name} has joined guild {member.guild.name}')
        ucid = await self.bot.get_ucid_by_member(member)
        if ucid and self.bot.locals.get('autoban', False):
            await self.bus.unban(ucid)
        if self.bot.locals.get('greeting_dm'):
            try:
                channel = await member.create_dm()
                await channel.send(self.bot.locals['greeting_dm'].format(
                    name=member.display_name, guild=member.guild.name))
            except discord.Forbidden:
                self.log.debug("Could not send greeting DM to user {} due to their Discord limitations.".format(
                    member.display_name))
        autorole = self.bot.locals.get('autorole', {}).get('on_join')
        if autorole:
            try:
                await member.add_roles(self.bot.get_role(autorole))
            except discord.Forbidden:
                await self.bot.audit('permission "Manage Roles" missing.', user=self.bot.member)
            except discord.NotFound:
                await self.bot.audit(f"Can't assign autorole {autorole}. This role does not exist.")
            except Exception as ex:
                self.log.exception(ex)

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        self.bot.log.debug(f'Member {member.display_name} has left the discord')
        ucid = await self.bot.get_ucid_by_member(member)
        if ucid and self.bot.locals.get('autoban', False):
            self.bot.log.debug(f'- Banning them on our DCS servers due to AUTOBAN')
            await self.bus.ban(ucid, self.bot.member.display_name, 'Player left discord.')


async def setup(bot: DCSServerBot):
    await bot.add_cog(Admin(bot, AdminEventListener))
