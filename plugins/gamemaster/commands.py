import asyncio
import aiofiles
import aiohttp
import discord
import json
import os
import psycopg
import re

from core import Plugin, utils, Report, Status, Server, Coalition, Channel, command, Group, get_translation, PlayerType, \
    Player, ConfigModal
from discord import app_commands
from discord.app_commands import Range
from discord.ext import commands
from jsonschema import ValidationError
from jsonschema.validators import validate
from psycopg.rows import dict_row
from services.bot import DCSServerBot
from typing import Literal

from .listener import GameMasterEventListener
from .upload import GameMasterUploadHandler
from .views import CampaignModal, ScriptModal, MessageModal, MessageView

_ = get_translation(__name__.split('.')[1])

#: Foothold Config attachments are owned by the Foothold plugin's uploader, never a GameMaster script.
FOOTHOLD_CONFIG_PATTERN = re.compile(r'^foothold[ _-]*config.*\.lua$', re.IGNORECASE)


def is_foothold_config(filename: str) -> bool:
    """True for a Foothold Config .lua attachment name (handled by the Foothold plugin)."""
    basename = os.path.basename(str(filename).replace('\\', '/'))
    return bool(FOOTHOLD_CONFIG_PATTERN.fullmatch(basename))


async def scriptfile_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    try:
        server: Server = await utils.ServerTransformer().transform(interaction, interaction.namespace.server)
        if not server:
            return []
        base_dir = os.path.join(await server.get_missions_dir(), 'Scripts')
        exp_base, file_list = await server.node.list_directory(base_dir, pattern='*.lua', traverse=True)
        return [
            app_commands.Choice[str](name=os.path.relpath(x, exp_base), value=os.path.relpath(x, exp_base))
            for x in file_list
            if not current or current.casefold() in x.casefold()
        ][:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


async def recipient_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    try:
        async with interaction.client.apool.connection() as conn:
            cursor = await conn.execute("""
                SELECT DISTINCT p.name, p.ucid 
                FROM players p, messages m
                WHERE p.ucid = m.player_ucid
                AND (name ILIKE %s OR ucid ILIKE %s)
                LIMIT 25
            """, ('%' + current + '%', '%' + current + '%'))
            return [
                app_commands.Choice[int](name=f"{row[0]} (ucid={row[1]})", value=row[1])
                async for row in cursor
            ]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


async def campaign_servers_autocomplete(interaction: discord.Interaction, _current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    try:
        campaign_name = interaction.namespace.campaign
        async with interaction.client.apool.connection() as conn:
            cursor = await conn.execute("""
                SELECT DISTINCT server_name FROM campaigns_servers
                WHERE campaign_id IN (
                    SELECT id FROM campaigns WHERE name = %s 
                ) 
                LIMIT 25
            """, (campaign_name, ))
            return [
                app_commands.Choice[str](name=row[0], value=row[0])
                async for row in cursor
            ]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


class GameMaster(Plugin[GameMasterEventListener]):

    #: The tables ``prune()`` deletes from: the once-per-run ``ANALYZE`` pass names exactly these.
    PRUNE_RELATIONS = ("campaigns",)

    async def install(self) -> bool:
        init = await super().install()
        for server in self.bot.servers.values():
            if 'coalitions' in server.locals:
                self.log.debug(f'  - Updating "{server.name}":serverSettings.lua for coalitions')
                advanced = server.settings['advanced']
                if advanced['allow_players_pool'] != server.locals['coalitions'].get('allow_players_pool', False):
                    advanced['allow_players_pool'] = server.locals['coalitions'].get('allow_players_pool', False)
                    server.settings['advanced'] = advanced
        return init

    async def prune(self, conn: psycopg.AsyncConnection, days: int) -> None:
        self.log.debug('Pruning Gamemaster ...')
        await conn.execute("DELETE FROM campaigns WHERE stop < (DATE(now() AT TIME ZONE 'utc') - %s::interval)",
                           (f'{days} days', ))
        await self.analyze_relations(conn, *self.PRUNE_RELATIONS)
        self.log.debug('Gamemaster pruned.')

    @command(description=_('Send a chat message to DCS'))
    @app_commands.guild_only()
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    async def chat(self, interaction: discord.Interaction,
                   server: app_commands.Transform[Server, utils.ServerTransformer(status=[Status.RUNNING])],
                   message: str):
        if server.status != Status.RUNNING:
            await interaction.response.send_message(_("Server {} is not running.").format(server.name), ephemeral=True)
            return
        await server.send_to_dcs({
            "command": "sendChatMessage",
            "channel": interaction.channel.id,
            "message": message,
            "from": interaction.user.display_name
        })
        await interaction.response.send_message(_('Message sent.'), ephemeral=utils.get_ephemeral(interaction))

    @command(description=_('Sends a popup to a coalition\n'))
    @app_commands.guild_only()
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    async def popup(self, interaction: discord.Interaction,
                    server: app_commands.Transform[Server, utils.ServerTransformer(status=[Status.RUNNING])],
                    to: Literal['all', 'red', 'blue'], message: str, time: Range[int, 1, 30] | None = -1):
        if server.status != Status.RUNNING:
            await interaction.response.send_message(_("Server {} is not running.").format(server.name), ephemeral=True)
            return
        await server.sendPopupMessage(Coalition(to), message, time, interaction.user.display_name)
        await interaction.response.send_message(_('Message sent.'), ephemeral=utils.get_ephemeral(interaction))

    @command(description=_('Sends a popup to all servers'))
    @app_commands.guild_only()
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    async def broadcast(self, interaction: discord.Interaction, to: Literal['all', 'red', 'blue'], message: str,
                        time: Range[int, 1, 30] | None = -1):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        received: dict[str, bool] = {}
        for server in self.bot.get_servers(manager=interaction.user).values():
            if server.status != Status.RUNNING:
                received[server.display_name] = False
                continue
            await server.sendPopupMessage(Coalition(to), message, time, interaction.user.display_name)
            received[server.display_name] = True
        embed = discord.Embed(colour=discord.Colour.blue())
        embed.title = _("The message was sent to the following servers")
        embed.description = f"```{message}```"
        names = []
        status = []
        for name, stat in received.items():
            names.append(name)
            status.append(':white_check_mark:' if stat else ':x:')
        embed.add_field(name=_("Server"), value='\n'.join(names))
        embed.add_field(name=_("Message sent"), value='\n'.join(status))
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)

    @command(description=_('Set or get a flag inside the mission'))
    @app_commands.guild_only()
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    async def flag(self, interaction: discord.Interaction,
                   server: app_commands.Transform[Server, utils.ServerTransformer(status=[Status.RUNNING])],
                   flag: str, value: int | None = None):
        if server.status != Status.RUNNING:
            await interaction.response.send_message(_("Server {} is not running.").format(server.name), ephemeral=True)
            return
        ephemeral = utils.get_ephemeral(interaction)
        if value is not None:
            await server.send_to_dcs({
                "command": "setFlag",
                "flag": flag,
                "value": value
            })
            await interaction.response.send_message(_("Flag {flag} set to {value}.").format(flag=flag, value=value),
                                                    ephemeral=ephemeral)
        else:
            data = await server.send_to_dcs_sync({"command": "getFlag", "flag": flag})
            await interaction.response.send_message(_("Flag {flag} has value {value}.").format(
                flag=flag, value=data['value']), ephemeral=ephemeral)

    @command(description=_('Set or get a mission variable'))
    @app_commands.guild_only()
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    async def variable(self, interaction: discord.Interaction,
                       server: app_commands.Transform[Server, utils.ServerTransformer(status=[Status.RUNNING])],
                       name: str, value: str | None = None):
        if server.status != Status.RUNNING:
            await interaction.response.send_message(_("Server {} is not running.").format(server.name), ephemeral=True)
            return
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        if value is not None:
            await server.send_to_dcs({
                "command": "setVariable",
                "name": name,
                "value": value
            })
            await interaction.followup.send(_("Variable {name} set to {value}.").format(name=name, value=value),
                                            ephemeral=ephemeral)
        else:
            try:
                data = await server.send_to_dcs_sync({"command": "getVariable", "name": name})
            except (TimeoutError, asyncio.TimeoutError):
                await interaction.followup.send(
                    _('Timeout while retrieving variable. Most likely a lua error occurred. Check your dcs.log.'),
                    ephemeral=True)
                return
            if 'value' in data:
                await interaction.followup.send(
                    _("Variable {name} has value {value}.").format(name=name, value=data['value']), ephemeral=ephemeral)
            else:
                await interaction.followup.send(_("Variable {} is not set.").format(name), ephemeral=ephemeral)

    @command(description=_('Calls any function inside the mission'))
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    @app_commands.guild_only()
    async def do_script(self, interaction: discord.Interaction,
                        server: app_commands.Transform[Server, utils.ServerTransformer(status=[
                            Status.RUNNING, Status.PAUSED
                        ])]):
        if server.status not in [Status.RUNNING, Status.PAUSED]:
            await interaction.response.send_message(_("Server {} is not running.").format(server.name), ephemeral=True)
            return
        modal = ScriptModal(server, utils.get_ephemeral(interaction))
        await interaction.response.send_modal(modal)

    @command(description=_('Loads a lua file into the mission'))
    @app_commands.guild_only()
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    @app_commands.autocomplete(filename=scriptfile_autocomplete)
    async def do_script_file(self, interaction: discord.Interaction,
                             server: app_commands.Transform[Server, utils.ServerTransformer(status=[
                                 Status.RUNNING, Status.PAUSED
                             ])],
                             filename: str):
        if server.status not in [Status.RUNNING, Status.PAUSED]:
            await interaction.response.send_message(_("Server {} is not running.").format(server.name), ephemeral=True)
            return
        filename = os.path.join('Missions', 'Scripts', filename)
        await server.send_to_dcs({
            "command": "do_script_file",
            "file": filename.replace('\\', '/')
        })
        await interaction.response.send_message(_('Script loaded.'), ephemeral=utils.get_ephemeral(interaction))
        await self.bot.audit(f"loaded LUA script {filename}", user=interaction.user, server=server)

    marker = Group(name="marker", description=_("Manage markers on the map"))

    @marker.command(description=_('Sets a marker onto the map'))
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    @app_commands.guild_only()
    async def set(self, interaction: discord.Interaction,
                  server: app_commands.Transform[Server, utils.ServerTransformer(status=[
                      Status.RUNNING, Status.PAUSED
                  ])],
                  to: Literal['all', 'red', 'blue']):
        if server.status not in [Status.RUNNING, Status.PAUSED]:
            await interaction.response.send_message(_("Server {} is not running.").format(server.name), ephemeral=True)
            return

        modal = ConfigModal(title="Marker Values", config={
            "lat": {
                "type": str,
                "label": "LAT",
                "required": True
            },
            "lon": {
                "type": str,
                "label": "LAT",
                "required": True
            },
            "text": {
                "type": str,
                "label": "Text",
                "required": True
            },
            "readonly": {
                "type": bool,
                "label": "Read Only",
                "default": False,
                "required": False
            },
            "message": {
                "type": str,
                "label": "Popup Message",
                "required": False
            }
        })
        await interaction.response.send_modal(modal)
        if await modal.wait():
            return

        config = utils.DictWrapper(modal.value, return_none=True)
        marker_id = await server.setMarker(
            Coalition(to), config.lat, config.lon, config.text, config.readonly, config.message
        )
        await interaction.followup.send(_("Marker {} set").format(marker_id))

    @marker.command(description=_('Removes a marker from the map'))
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    @app_commands.guild_only()
    async def remove(self, interaction: discord.Interaction,
                     server: app_commands.Transform[Server, utils.ServerTransformer(status=[
                         Status.RUNNING, Status.PAUSED
                     ])],
                     marker_id: int):
        if server.status not in [Status.RUNNING, Status.PAUSED]:
            await interaction.response.send_message(_("Server {} is not running.").format(server.name), ephemeral=True)
            return

        await server.removeMarker(marker_id)
        await interaction.followup.send(_("Marker {} removed").format(marker_id))

    @command(description=_('Reset coalition cooldown'))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def reset_coalition(self, interaction: discord.Interaction,
                              server: app_commands.Transform[Server, utils.ServerTransformer(
                                  status=[Status.PAUSED, Status.RUNNING])],
                              player: app_commands.Transform[Player, utils.PlayerTransformer(active=True)]):
        ephemeral = utils.get_ephemeral(interaction)
        if not server.locals.get('coalitions'):
            await interaction.response.send_message(_("The coalition system is not enabled on this server."),
                                                    ephemeral=True)
            return

        if not await utils.yn_question(
                interaction,
                _('Do you want to reset the coalition-bindings from player {}?').format(player.display_name),
                ephemeral=ephemeral
        ):
            await interaction.followup.send('Aborted.', ephemeral=ephemeral)
            return
        try:
            await self.eventlistener.reset_coalition(server, player)
            await interaction.followup.send(_('Coalition bindings for player {} reset.').format(player.display_name),
                                            ephemeral=ephemeral)
        except discord.Forbidden:
            await interaction.followup.send(_('The bot is missing the "Manage Roles" permission!'), ephemeral=ephemeral)
            await self.bot.audit(f'permission "Manage Roles" missing.', user=self.bot.member)

    @command(description=_('Reset all coalition cooldowns'))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def reset_coalitions(self, interaction: discord.Interaction,
                               server: app_commands.Transform[Server, utils.ServerTransformer(
                                   status=[Status.PAUSED, Status.RUNNING])] | None = None):
        ephemeral = utils.get_ephemeral(interaction)
        if not await utils.yn_question(interaction,
                                       _('Do you want to mass-reset all coalition-bindings from your players?'),
                                       ephemeral=ephemeral):
            await interaction.followup.send('Aborted.', ephemeral=ephemeral)
            return
        try:
            if server:
                await self.eventlistener.reset_coalitions(server, True)
                await interaction.followup.send(
                    _('Coalition bindings reset for all players on server {}.').format(server.display_name),
                    ephemeral=ephemeral
                )
            else:
                for server in self.bot.get_servers(manager=interaction.user).values():
                    if not server.locals.get('coalitions'):
                        continue
                    await self.eventlistener.reset_coalitions(server, True)
                await interaction.followup.send(_('Coalition bindings reset for all players.'), ephemeral=ephemeral)
        except discord.Forbidden:
            await interaction.followup.send(_('The bot is missing the "Manage Roles" permission!'), ephemeral=ephemeral)
            await self.bot.audit(f'permission "Manage Roles" missing.', user=self.bot.member)

    # New command group "/campaign"
    campaign = Group(name="campaign", description=_("Commands to manage DCS campaigns"))

    @campaign.command(name='list', description=_("Lists all (active) campaigns"))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.describe(active=_("Display only active campaigns"))
    async def _list(self, interaction: discord.Interaction, active: bool | None = True):
        report = Report(self.bot, self.plugin_name, 'active-campaigns.json' if active else 'all-campaigns.json')
        env = await report.render()
        await interaction.response.send_message(embed=env.embed, ephemeral=utils.get_ephemeral(interaction))

    @campaign.command(description=_("Campaign info"))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.autocomplete(campaign=utils.campaign_autocomplete)
    async def info(self, interaction: discord.Interaction, campaign: str):
        report = Report(self.bot, self.plugin_name, 'campaign.json')
        env = await report.render(campaign=await utils.get_campaign(self.node, campaign), title=_('Campaign Overview'))
        await interaction.response.send_message(embed=env.embed, ephemeral=utils.get_ephemeral(interaction))

    @campaign.command(description=_("Edit Campaign"))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.autocomplete(campaign=utils.campaign_autocomplete)
    async def edit(self, interaction: discord.Interaction, campaign: str):
        ephemeral = utils.get_ephemeral(interaction)
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("""
                    SELECT * FROM campaigns WHERE name = %s
                """, (campaign, ))
                row = await cursor.fetchone()
                if not row:
                    await interaction.response.send_message(_('Campaign not found.'), ephemeral=True)
                    return
                modal = CampaignModal(name=campaign, start=row['start'], end=row['stop'], description=row['description'],
                                      image_url=row['image_url'])
                await interaction.response.send_modal(modal)
                if await modal.wait():
                    return

                await conn.execute("""
                    UPDATE campaigns SET start = %s, stop = %s, description = %s, image_url = %s 
                    WHERE name=%s
                """, (modal.start, modal.end, modal.description.value, modal.image_url.value, campaign))
                await interaction.followup.send(_('Campaign {} updated.').format(campaign),
                                                        ephemeral=ephemeral)

    @campaign.command(description=_("Add a campaign"))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def add(self, interaction: discord.Interaction):
        ephemeral = utils.get_ephemeral(interaction)
        modal = CampaignModal()
        await interaction.response.send_modal(modal)
        if await modal.wait():
            return
        try:
            servers = await utils.server_selection(self.bot, interaction,
                                                   title=_("Select all servers for this campaign"),
                                                   multi_select=True, ephemeral=ephemeral)
            if not servers:
                await interaction.followup.send(_('Aborted.'), ephemeral=True)
                return
            if not isinstance(servers, list):
                servers = [servers]
            try:
                await self.eventlistener.campaign(
                    'add',
                    servers=servers,
                    name=modal.name.value,
                    description=modal.description.value,
                    image_url=modal.image_url.value,
                    start=modal.start,
                    end=modal.end
                )
                await interaction.followup.send(_("Campaign {} added.").format(modal.name.value), ephemeral=ephemeral)
            except psycopg.errors.ExclusionViolation:
                await interaction.followup.send(_("A campaign is already configured for this timeframe!"),
                                                ephemeral=ephemeral)
            except psycopg.errors.UniqueViolation:
                await interaction.followup.send(_("A campaign with this name already exists!"), ephemeral=ephemeral)
        except Exception as ex:
            self.log.exception(ex)

    @campaign.command(description=_("Add a server to an existing campaign\n"))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.autocomplete(campaign=utils.campaign_autocomplete)
    async def add_server(self, interaction: discord.Interaction, campaign: str,
                         server: app_commands.Transform[Server, utils.ServerTransformer]):
        ephemeral = utils.get_ephemeral(interaction)
        try:
            async with self.apool.connection() as conn:
                await conn.execute("""
                    INSERT INTO campaigns_servers (campaign_id, server_name) 
                    SELECT id, %s FROM campaigns WHERE name = %s 
                    ON CONFLICT DO NOTHING
                    """, (server.name, campaign))
            await interaction.response.send_message(
                _("Server {server} added to campaign {campaign}.").format(server=server.name, campaign=campaign),
                ephemeral=ephemeral)
        except psycopg.errors.UniqueViolation:
            await interaction.response.send_message(
                _("Server {server} is already part of the campaign {campaign}!").format(
                    server=server.name, campaign=campaign), ephemeral=ephemeral)

    @campaign.command(description=_("Delete a server from a campaign\n"))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.autocomplete(campaign=utils.campaign_autocomplete)
    @app_commands.rename(server_name='server')
    @app_commands.autocomplete(server_name=campaign_servers_autocomplete)
    async def delete_server(self, interaction: discord.Interaction, campaign: str, server_name: str):
        ephemeral = utils.get_ephemeral(interaction)
        async with self.apool.connection() as conn:
            await conn.execute("""
                DELETE FROM campaigns_servers
                WHERE campaign_id = (
                    SELECT id FROM campaigns WHERE name = %s 
                ) AND server_name = %s 
                """, (campaign, server_name))
        await interaction.response.send_message(
            _("Server {server} deleted from campaign {campaign}.").format(server=server_name, campaign=campaign),
            ephemeral=ephemeral)

    @campaign.command(description=_("Delete a campaign"))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.autocomplete(campaign=utils.campaign_autocomplete)
    async def delete(self, interaction: discord.Interaction, campaign: str):
        ephemeral = utils.get_ephemeral(interaction)
        if await utils.yn_question(interaction, _('Do you want to delete campaign "{}"?').format(campaign),
                                   ephemeral=ephemeral):
            await self.eventlistener.campaign('delete', name=campaign)
            await interaction.followup.send(_("Campaign deleted."), ephemeral=ephemeral)
        else:
            await interaction.followup.send(_('Aborted.'), ephemeral=ephemeral)

    @campaign.command(description=_("Start a campaign"))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def start(self, interaction: discord.Interaction, campaign: str):
        ephemeral = utils.get_ephemeral(interaction)
        try:
            await interaction.response.defer(ephemeral=True)
            servers = await utils.server_selection(self.bot, interaction,
                                                   title=_("Select all servers for this campaign"),
                                                   multi_select=True, ephemeral=ephemeral)
            if not isinstance(servers, list):
                servers = [servers]
            await self.eventlistener.campaign('start', servers=servers, name=campaign)
            await interaction.followup.send(_("Campaign {} started.").format(campaign), ephemeral=ephemeral)
        except psycopg.errors.ExclusionViolation:
            await interaction.followup.send(_("A campaign is already configured for this timeframe!"),
                                            ephemeral=ephemeral)
        except psycopg.errors.UniqueViolation:
            await interaction.followup.send(_("A campaign with this name already exists!"), ephemeral=ephemeral)

    @campaign.command(description=_("Stop a campaign"))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.autocomplete(campaign=utils.campaign_autocomplete)
    async def stop(self, interaction: discord.Interaction, campaign: str):
        ephemeral = utils.get_ephemeral(interaction)
        if await utils.yn_question(interaction, _('Do you want to stop campaign "{}"?').format(campaign),
                                   ephemeral=ephemeral):
            await self.eventlistener.campaign('stop', name=campaign)
            await interaction.followup.send(_("Campaign stopped."), ephemeral=ephemeral)
        else:
            await interaction.followup.send(_('Aborted.'), ephemeral=ephemeral)

    # New command group "/message"
    message = Group(name="message", description=_("Commands to manage user messages"))

    @message.command(description=_('Sends a message to a user'))
    @app_commands.guild_only()
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    async def send(self, interaction: discord.Interaction,
                   to: app_commands.Transform[discord.Member | str, utils.UserTransformer(
                       sel_type=PlayerType.PLAYER)], acknowledge: bool | None = True):
        modal = MessageModal()
        await interaction.response.send_modal(modal)
        if await modal.wait():
            return
        if isinstance(to, str):
            ucid = to
        elif isinstance(to, discord.Member):
            ucid = await self.bot.get_ucid_by_member(to)
            if not ucid:
                await interaction.followup.send(_("User is not linked."), ephemeral=True)
                return
        else:
            await interaction.followup.send(_("Unknown user {}!").format(to), ephemeral=True)
            return
        async with self.apool.connection() as conn:
            await conn.execute("""
                INSERT INTO messages (sender, player_ucid, message, ack) 
                VALUES (%s, %s, %s, %s)
            """, (interaction.user.display_name, ucid, modal.message.value, acknowledge))
            await interaction.followup.send(_("Message will be displayed to the user."),
                                            ephemeral=utils.get_ephemeral(interaction))

    @message.command(description=_('Lists active messages'), name='list')
    @app_commands.guild_only()
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    async def _list(self, interaction: discord.Interaction):
        def formatter(rows, _marker, _marker_emoji):
            embed = discord.Embed(title=_('Messages'), color=discord.Color.blue())
            ids = []
            receiver = []
            time = []
            for i in range(0, len(rows)):
                row = rows[i]
                ids.append(chr(0x30 + i + 1) + '\u20E3')
                receiver.append(row['name'])
                time.append(row['time'].strftime('%Y-%m-%d %H:%M:%S'))
            embed.add_field(name=_("No."), value="\n".join(ids), inline=True)
            embed.add_field(name=_("Receiver"), value="\n".join(receiver), inline=True)
            embed.add_field(name=_("Time"), value="\n".join(time), inline=True)
            return embed

        await interaction.response.defer()
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("""
                    SELECT m.sender, p.name, p.ucid, m.message, m.ack, m.time 
                    FROM messages m JOIN players p ON m.player_ucid = p.ucid 
                    ORDER BY id DESC
                """)
                rows = await cursor.fetchall()
                n = await utils.selection_list(interaction, rows, formatter)
                if n >= 0:
                    row = rows[n]
                    await self._edit(interaction, row['ucid'], ephemeral=False)

    async def _edit(self, interaction: discord.Interaction, ucid: str, ephemeral: bool = False):
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("SELECT * FROM messages WHERE player_ucid = %s ORDER BY id", (ucid, ))
                messages = await cursor.fetchall()
        if not messages:
            await interaction.followup.send(_("No messages found."), ephemeral=ephemeral)
        user = await self.bot.get_member_or_name_by_ucid(ucid)
        if user:
            view = MessageView(messages, user)
            embed = await view.render()
            msg = await interaction.followup.send(embed=embed, view=view, ephemeral=ephemeral)
            try:
                await view.wait()
            finally:
                await msg.delete()

    @message.command(description=_('Edit or delete a user-message'))
    @app_commands.guild_only()
    @utils.app_has_roles(['DCS Admin', 'GameMaster'])
    @app_commands.autocomplete(ucid=recipient_autocomplete)
    async def edit(self, interaction: discord.Interaction, ucid: str):
        ephemeral = utils.get_ephemeral(interaction)
        await interaction.response.defer(ephemeral=ephemeral)
        await self._edit(interaction, ucid, ephemeral)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return

        if message.attachments:
            if not isinstance(message.author, discord.Member):
                member = await self.bot.get_member(message.author.id)
                if not member:
                    return
                # this is quite a hack honestly, but it works
                message.author = member

            patterns = [r'\.lua$', r'\.json$']
            config = self.get_config().get('uploads', {})
            if GameMasterUploadHandler.is_valid(
                    message,
                    patterns=patterns,
                    roles=config.get('discord', self.bot.roles['DCS Admin'])
            ):
                attachments = []
                async with aiofiles.open('plugins/gamemaster/schemas/embed_schema.json', mode='r') as infile:
                    schema = json.loads(await infile.read())
                for attachment in message.attachments:
                    if attachment.filename.endswith('.lua'):
                        if is_foothold_config(attachment.filename):
                            continue
                        attachments.append(attachment)
                        continue
                    async with aiohttp.ClientSession() as session:
                        async with session.get(attachment.url, proxy=self.node.proxy,
                                               proxy_auth=self.node.proxy_auth) as response:
                            if response.status == 200:
                                data = await response.json(encoding="utf-8")
                                try:
                                    validate(instance=data, schema=schema)
                                    attachments.append(attachment)
                                except ValidationError:
                                    continue

                # no valid attachment found
                if not attachments:
                    return

                server = await GameMasterUploadHandler.get_server(message)
                if not server or not config.get('enabled', True):
                    return
                handler = GameMasterUploadHandler(plugin=self, server=server, message=message, patterns=patterns)
                try:
                    base_dir = utils.format_string(
                        config.get('script_dir', os.path.join(await handler.server.get_missions_dir(), 'Scripts')),
                        server=server, instance=server.instance
                    )
                    await handler.upload(base_dir, attachments=attachments)
                    return
                except Exception as ex:
                    self.log.exception(ex)
                finally:
                    await message.delete()

        # relay Discord chat to DCS - needs readable content
        if not self.bot.intents.message_content:
            return

        for server in self.bot.servers.values():
            if server.status != Status.RUNNING:
                continue
            if 'coalitions' in server.locals:
                sides = utils.get_sides(self.bot, message, server)
                if Coalition.BLUE in sides and server.channels[Channel.COALITION_BLUE_CHAT] == message.channel.id:
                    # TODO: ignore messages for now, as DCS does not understand the coalitions yet
                    # await server.sendChatMessage(Coalition.BLUE, message.content, message.author.display_name)
                    pass
                elif Coalition.RED in sides and server.channels[Channel.COALITION_RED_CHAT] == message.channel.id:
                    # TODO:  ignore messages for now, as DCS does not understand the coalitions yet
                    # await server.sendChatMessage(Coalition.RED, message.content, message.author.display_name)
                    pass
            if server.channels[Channel.CHAT] and server.channels[Channel.CHAT] == message.channel.id:
                if not message.content.startswith('/'):
                    await server.sendChatMessage(Coalition.ALL, message.content, message.author.display_name)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        async with self.apool.connection() as conn:
            async for row in await conn.execute("""
                SELECT DISTINCT c.server_name, c.coalition 
                FROM players p 
                JOIN coalitions c ON p.ucid = c.player_ucid
                WHERE p.discord_id = %s
                AND c.coalition_leave IS NULL
            """, (member.id, )):
                server = self.bot.get_server(row[0])
                if not server or 'coalitions' not in server.locals:
                    return
                roles = {
                    'red': self.bot.get_role(server.locals['coalitions']['red_role']),
                    'blue': self.bot.get_role(server.locals['coalitions']['blue_role'])
                }
                try:
                    await member.add_roles(roles[row[1]])
                    self.log.debug(
                        f"=> Rejoined member {member.display_name} got their role {roles[row[1]].name} back.")
                except discord.Forbidden:
                    await self.bot.audit(_('permission "Manage Roles" missing.'), user=self.bot.member)


async def setup(bot: DCSServerBot):
    await bot.add_cog(GameMaster(bot, GameMasterEventListener))
