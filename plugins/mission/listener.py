from __future__ import annotations
import asyncio
import discord
import os
import shlex

from copy import deepcopy
from core import utils, EventListener, PersistentReport, Plugin, Report, Status, Side, Player, Coalition, \
    Channel, DataObjectFactory, event, chat_command, ChatCommand, get_translation
from datetime import datetime, timezone
from discord import ButtonStyle
from discord.ext import tasks
from discord.ui import View, Button
from functools import partial
from pathlib import Path
from psycopg.rows import dict_row
from typing import TYPE_CHECKING, Callable, Coroutine, cast, Any

from . import chatlog
from .menu import read_menu_config, filter_menu
from ..missionstats.commands import MissionStatistics

if TYPE_CHECKING:
    from core import Server
    from .commands import Mission

_ = get_translation(__name__.split('.')[1])

RATE_LIMIT_SLEEP = 1.2


def _ban_targets(server: Server, servers: dict) -> list[str]:
    """The servers a ban raised on *server* covers.

    Every server whose ``managed_by`` names one of *server*'s own; an empty list means *server*
    declares no ``managed_by`` and the ban is bot-wide.
    """
    managed_by = server.locals.get('managed_by') or []
    if not managed_by:
        return []
    return [name for name, srv in servers.items()
            if (srv.locals.get('managed_by') or [])
            and not set(srv.locals['managed_by']).isdisjoint(managed_by)]


class DevNullQueue(asyncio.Queue):
    async def put(self, item: Any) -> None:
        return

    def put_nowait(self, item: Any) -> None:
        return None

    def empty(self) -> bool:
        return True

    def qsize(self) -> int:
        return 0

    def task_done(self) -> None:
        return None


class MissionEventListener(EventListener["Mission"]):
    EVENT_TEXTS = {
        Side.BLUE: {
            'takeoff': '```ansi\n\u001b[0;34mBLUE player {} took off from {}.```',
            'landing': '```ansi\n\u001b[0;34mBLUE player {} landed at {}.```',
            'eject': '```ansi\n\u001b[0;34mBLUE player {} ejected.```',
            'crash': '```ansi\n\u001b[0;34mBLUE player {} crashed.```',
            'pilot_death': '```ansi\n\u001b[0;34mBLUE player {} died.```',
            'kill': '```ansi\n\u001b[0;34mBLUE {} in {} killed {} {} in {} with {}.```',
            'friendly_fire': '```ansi\n\u001b[1;33mBLUE {} FRIENDLY FIRE onto {} with {}.```',
            'self_kill': '```ansi\n\u001b[0;34mBLUE player {} killed themselves - Ooopsie!```',
            'change_slot': '```ansi\n\u001b[0;34m{} player {} occupied {} {}.```',
            'spectators': '```ansi\n\u001b[0;34mBLUE player {} returned to Spectators```',
            'disconnect': '```ansi\n\u001b[0;34mBLUE player {} disconnected from server {}.```',
            'S_EVENT_SHOT': '```ansi\n\u001b[0;34mBLUE {} in {} shot at {} {} in {} with {}.```',
            'S_EVENT_HIT': '```ansi\n\u001b[0;34mBLUE {} in {} hit {} {} in {}.```'
        },
        Side.RED: {
            'takeoff': '```ansi\n\u001b[0;31mRED player {} took off from {}.```',
            'landing': '```ansi\n\u001b[0;31mRED player {} landed at {}.```',
            'eject': '```ansi\n\u001b[0;31mRED player {} ejected.```',
            'crash': '```ansi\n\u001b[0;31mRED player {} crashed.```',
            'pilot_death': '```ansi\n\u001b[0;31mRED player {} died.```',
            'kill': '```ansi\n\u001b[0;31mRED {} in {} killed {} {} in {} with {}.```',
            'friendly_fire': '```ansi\n\u001b[1;33mRED {} FRIENDLY FIRE onto {} with {}.```',
            'self_kill': '```ansi\n\u001b[0;31mRED player {} killed themselves - Ooopsie!```',
            'change_slot': '```ansi\n\u001b[0;31m{} player {} occupied {} {}.```',
            'spectators': '```ansi\n\u001b[0;31mRED player {} returned to Spectators```',
            'disconnect': '```ansi\n\u001b[0;31mRED player {} disconnected from server {}.```',
            'S_EVENT_SHOT': '```ansi\n\u001b[0;31mRED {} in {} shot at {} {} in {} with {}.```',
            'S_EVENT_HIT': '```ansi\n\u001b[0;31mRED {} in {} hit {} {} in {}.```'
        },
        Side.NEUTRAL: {
            'connect': '```\nPlayer {} connected to server {}```',
            'disconnect': '```\nPlayer {} disconnected from server {}```',
            'spectators': '```ansi\n\u001b[0;32mNEUTRAL player {} returned to Spectators```',
            'takeoff': '```ansi\n\u001b[0;32mNEUTRAL player {} took off from {}.```',
            'landing': '```ansi\n\u001b[0;32mNEUTRAL player {} landed at {}.```',
            'eject': '```ansi\n\u001b[0;32mNEUTRAL player {} ejected.```',
            'crash': '```ansi\n\u001b[0;32mNEUTRAL player {} crashed.```',
            'pilot_death': '```ansi\n\u001b[0;32mNEUTRAL player {} died.```',
            'kill': '```ansi\n\u001b[0;32mNEUTRAL {} in {} killed {} {} in {} with {}.```',
            'friendly_fire': '```ansi\n\u001b[1;33mNEUTRAL {} FRIENDLY FIRE onto {} with {}.```',
            'self_kill': '```ansi\n\u001b[0;32mNEUTRAL player {} killed themselves - Ooopsie!```',
            'change_slot': '```ansi\n\u001b[0;32m{} player {} occupied {} {}.```'
        },
        Side.UNKNOWN: {
            'takeoff': '```\n{} took off from {}.```',
            'landing': '```\n{} landed at {}.```',
            'eject': '```\n{} ejected.```',
            'crash': '```\n{} crashed.```',
            'pilot_death': '```\n{} died.```',
            'kill': '```\n{} in {} killed {} {} in {} with {}.```',
            'friendly_fire': '```ansi\n\u001b[1;33m{} FRIENDLY FIRE onto {} with {}.```',
            'self_kill': '```\n{} killed themselves - Ooopsie!```'
        }
    }

    def __init__(self, plugin: "Mission"):
        super().__init__(plugin)
        self.queue: dict[int, asyncio.Queue[str]] = {}
        self.player_embeds: dict[str, bool] = {}
        self.mission_embeds: dict[str, bool] = {}
        self.alert_fired: dict[str, bool] = {}
        self.whitelist: set[str] = set()
        self.restart_pending: dict[str, bool] = {}
        self.mission_stats: dict[str, bool] = {}
        # start schedulers
        utils.safe_start(self.print_queue)
        utils.safe_start(self.update_player_embed)
        utils.safe_start(self.update_mission_embed)

    async def shutdown(self):
        await utils.safe_cancel(self.print_queue)
        await self.work_queue()
        await utils.safe_cancel(self.update_player_embed)
        await utils.safe_cancel(self.update_mission_embed)

    async def can_run(self, command: ChatCommand, server: Server, player: Player) -> bool:
        if command.name == '911' and not self.bot.get_admin_channel(server):
            return False
        return await super().can_run(command, server, player)

    async def work_queue(self):
        channel_ids = list(self.queue.keys())
        for channel_id in channel_ids:
            q = self.queue[channel_id]
            if q.empty():
                continue

            _channel = self.bot.get_channel(channel_id)
            if not _channel:
                try:
                    _channel = await self.bot.fetch_channel(channel_id)
                except Exception:
                    pass
                if not _channel:
                    self.log.error(f"Channel {channel_id} does not exists. Please check your chat / events channels!")
                    self.queue[channel_id] = DevNullQueue()
                    continue

            messages = message_old = ''
            while not q.empty():
                message = await q.get()
                if message != message_old:
                    if len(messages + message) > 2000:
                        await _channel.send(messages)
                        await asyncio.sleep(RATE_LIMIT_SLEEP)
                        messages = message
                    else:
                        messages += message
                    message_old = message
                q.task_done()
            if messages:
                await _channel.send(messages)
                await asyncio.sleep(RATE_LIMIT_SLEEP)

    @tasks.loop(seconds=2)
    async def print_queue(self):
        try:
            await self.work_queue()
            if self.print_queue.seconds == 10:
                self.print_queue.change_interval(seconds=2)
        except discord.DiscordException as ex:
            self.log.exception(ex)
            self.print_queue.change_interval(seconds=10)
        except Exception as ex:
            self.log.debug("Exception in print_queue(): " + str(ex))

    @tasks.loop(seconds=30)
    async def update_player_embed(self):
        for server_name, update in self.player_embeds.copy().items():
            if not update:
                continue
            try:
                server = self.bot.servers.get(server_name)
                if server and not server.locals.get('coalitions'):
                    report = PersistentReport(self.bot, self.plugin_name, 'players.json',
                                              embed_name='players_embed', server=server)
                    await report.render(server=server, sides=[Coalition.BLUE, Coalition.RED])
                    # avoid rate limits
                    await asyncio.sleep(RATE_LIMIT_SLEEP)
            except Exception as ex:
                self.log.exception(ex)
            finally:
                self.player_embeds[server_name] = False

    @tasks.loop(seconds=30)
    async def update_mission_embed(self):
        for server_name, update in self.mission_embeds.copy().items():
            if not update:
                continue
            try:
                server = self.bot.servers.get(server_name)
                if not server or not server.settings:
                    continue
                report = PersistentReport(self.bot, self.plugin_name, 'serverStatus.json',
                                          embed_name='mission_embed', server=server)
                await report.render(server=server)
                # avoid rate limits
                await asyncio.sleep(RATE_LIMIT_SLEEP)
            except (TimeoutError, asyncio.TimeoutError):
                pass
            except Exception as ex:
                self.log.exception(ex)
            finally:
                self.mission_embeds[server_name] = False

    @print_queue.before_loop
    async def before_check(self):
        await self.bot.wait_until_ready()

    def get_mission_stats(self, server: Server) -> bool:
        if server.name not in self.mission_stats:
            # check if missionstats are enabled
            if self.get_config(server, plugin_name='missionstats').get('enabled', True):
                self.mission_stats[server.name] = True
            else:
                self.mission_stats[server.name] = False
        return self.mission_stats[server.name]

    @event(name="onChatMessage")
    async def onChatMessage(self, server: Server, data: dict) -> None:
        player = server.get_player(id=data['from'], active=True)
        if not player or not data.get('message'):
            return
        # The audience is the SENDER's own side on a coalition-only line and "all" on a broadcast.
        # The Lua states it explicitly; a Lua that predates that field sends only ``to``, so the
        # fallback derives the same answer from DCS's net constants: -2 (net.CHAT_TEAM) is the
        # coalition channel, -1 (net.CHAT_ALL) the server-wide broadcast.
        side = player.side.name.lower()
        audience = data.get('audience') or (side if data.get('to') == -2 else "all")
        chatlog.append(server, ucid=player.ucid, name=player.name, side=side,
                       audience=audience, text=data['message'])

    @event(name="sendMessage")
    async def sendMessage(self, server: Server, data: dict) -> None:
        channel_id = int(data['channel'])
        if channel_id == -1:
            channel_id = server.channels.get(Channel.EVENTS, -1)
        channel = self.bot.get_channel(channel_id)
        if channel:
            if not data.get('raw', False):
                message = "```" + data['message'] + "```"
            else:
                message = data['message']
            if 'mention' in data:
                message = ''.join([
                    self.bot.get_role(role).mention for role in self.bot.roles[data['mention']]
                ]) + message
            asyncio.create_task(channel.send(message))

    @event(name="sendEmbed")
    async def sendEmbed(self, server: Server, data: dict) -> None:
        embed = utils.format_embed(data)
        if 'id' in data and len(data['id']) > 0:
            channel = int(data['channel'])
            if channel == -1:
                channel = Channel.STATUS
            await self.bot.setEmbed(embed_name=data['id'], embed=embed, channel_id=channel, server=server)
        else:
            channel_id = int(data['channel'])
            if channel_id == -1:
                channel_id = server.channels[Channel.EVENTS]
            channel = self.bot.get_channel(channel_id)
            if channel:
                asyncio.create_task(channel.send(embed=embed))

    def send_dcs_event(self, server: Server, side: Side, message: str) -> None:
        events_channel = None
        if server.locals.get('coalitions'):
            if side == Side.RED:
                events_channel = server.channels.get(Channel.COALITION_RED_EVENTS, -1)
            elif side == Side.BLUE:
                events_channel = server.channels.get(Channel.COALITION_BLUE_EVENTS, -1)
        if not events_channel:
            events_channel = server.channels.get(Channel.EVENTS, -1)
        if int(events_channel) != -1:
            if events_channel not in self.queue:
                self.queue[events_channel] = asyncio.Queue()
            self.queue[events_channel].put_nowait(message)

    def display_mission_embed(self, server: Server):
        self.mission_embeds[server.name] = True

    # Display the list of active players
    def display_player_embed(self, server: Server):
        self.player_embeds[server.name] = True

    @event(name="callback")
    async def callback(self, server: Server, data: dict):
        if data['subcommand'] in ['startMission', 'restartMission', 'pause', 'shutdown', 'stop_server']:
            data['command'] = data['subcommand']
            asyncio.create_task(server.send_to_dcs(data))

    @staticmethod
    def _update_mission(server: Server, data: dict) -> None:
        if not server.current_mission:
            from core import Mission
            server.current_mission = DataObjectFactory().new(Mission, node=server.node, server=server,
                                                             map=data['current_map'], name=data['current_mission'])
        server.current_mission.update(data)

    async def _update_bans(self, server: Server):
        def get_until(until: datetime) -> str | int:
            if until.year == 9999:
                return 'never'
            else:
                return int(until.replace(tzinfo=timezone.utc).timestamp())

        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                batch = []
                async for ban in await cursor.execute("""
                    SELECT ucid, reason, banned_until 
                    FROM bans 
                    WHERE banned_until > (NOW() AT TIME ZONE 'utc')
                    AND (server_name IS NULL OR server_name = %s)
                """, (server.name, )):
                    batch.append({
                        "ucid": ban['ucid'],
                        "reason": ban['reason'],
                        "banned_until": get_until(ban['banned_until'])
                    })
                    if len(batch) >= 25:
                        await server.send_to_dcs({
                            "command": "ban",
                            "batch": batch
                        })
                        batch = []

            # send the remaining bans (if any) in the last batch
            if batch:
                await server.send_to_dcs({
                    "command": "ban",
                    "batch": batch
                })

    async def _watchlist_alert(self, server: Server, player: Player):
        admin_channel = self.bot.get_admin_channel(server)
        if not admin_channel:
            return
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("SELECT reason, created_by, created_at FROM watchlist WHERE player_ucid = %s",
                                    (player.ucid, ))
                row = await cursor.fetchone()
        if not row:
            return
        mentions = ''.join([self.bot.get_role(role).mention for role in self.bot.roles['DCS Admin']])
        embed = discord.Embed(title='Watchlist member joined!', colour=discord.Color.red())
        embed.description = "A user just joined that you put on the watchlist."
        embed.add_field(name="Server", value=server.name, inline=False)
        embed.add_field(name="Player", value=player.name)
        embed.add_field(name="UCID", value=player.ucid)
        embed.add_field(name='_ _', value='_ _')
        if player.member:
            embed.add_field(name="Member", value=player.member.display_name)
            embed.add_field(name="Discord ID", value=player.member.id)
            embed.add_field(name="_ _", value='_ _')
        embed.add_field(name="Reason", value=row.get('reason', 'n/a'))
        embed.add_field(name="Added by", value=row['created_by'])
        embed.add_field(name="Added at", value=f"<t:{int(row['created_at'].timestamp())}:f>")
        embed.set_footer(text="Players can be removed from the watchlist by using the /info command.")
        await admin_channel.send(mentions, embed=embed)

    async def _threshold_alert(self, server: Server, config: dict):
        if server.name in self.alert_fired:
            return
        role: str | None = config.get('role')
        if role:
            if role in self.bot.roles:
                mentions = ''.join([self.bot.get_role(_role).mention for _role in self.bot.roles[role]])
            else:
                mentions = self.bot.get_role(role).mention
        else:
            mentions = None
        embed = discord.Embed(title='Player Threshold Alert!', colour=discord.Color.red())
        min_threshold = config.get('min_threshold')
        max_threshold = config.get('max_threshold')
        if min_threshold:
            embed.description = f"Server {server.display_name} has less than {min_threshold} players."
        elif max_threshold:
            embed.description = f"Server {server.display_name} has more than {max_threshold} players."
        channel = self.bot.get_channel(config.get('channel', server.channels.get(Channel.STATUS, -1)))
        if channel:
            await channel.send(mentions, embed=embed)
        else:
            self.log.error("Player threshold configured, but channel is incorrect")
        self.alert_fired[server.name] = True

    @staticmethod
    async def _upload_user_roles(server: Server, player: Player):
        if not player.member or not player.verified:
            roles = []
        else:
            roles = [x.id for x in player.member.roles]
        await server.send_to_dcs({
            'command': 'uploadUserRoles',
            'ucid': player.ucid,
            'discord_id': player.member.id if player.member else None,
            'roles': roles
        })

    def _read_whitelist(self) -> set[str]:
        whitelist = Path(self.node.config_dir) / 'whitelist.txt'
        if not whitelist.exists():
            whitelist.touch()
        with whitelist.open('r', encoding='utf-8') as f:
            return set(f.read().splitlines())

    async def _upload_whitelist(self, server: Server):
        if not self.whitelist:
            self.whitelist = await asyncio.to_thread(self._read_whitelist)
        if self.whitelist:
            await server.send_to_dcs({
                'command': 'uploadWhitelist',
                'name_list': list(self.whitelist)
            })

    @event(name="registerDCSServer")
    async def registerDCSServer(self, server: Server, data: dict) -> None:
        channels = deepcopy(server.locals.get('channels', {}))
        if 'admin' not in channels:
            admin_channel = self.bot.get_admin_channel(server)
            if admin_channel:
                channels['admin'] = admin_channel.id

        # load parameters into DCS
        asyncio.create_task(server.send_to_dcs({
            'command': 'loadParams',
            'plugin': self.plugin_name,
            'params': {
                "chat_command_prefix": self.prefix,
                "profanity_filter": server.locals.get('profanity_filter', False),
                "no_join_with_cursename": server.locals.get('no_join_with_cursename', True),
                "messages": server.locals.get('messages'),
                "channels": channels,
                "slot_spamming": server.locals.get('slot_spamming'),
                "smart_bans": server.locals.get('smart_bans', True)
            }
        }))

        # init the profanity filter
        if server.locals.get('profanity_filter', False):
            asyncio.create_task(self._upload_whitelist(server))

        if not data.get('current_mission'):
            server.status = Status.STOPPED
            return
        self._update_mission(server, data)
        if data['channel'].startswith('sync-'):
            if not data.get('players'):
                server.clear_players()
                server.status = Status.STOPPED
                return
            asyncio.create_task(self._update_bans(server))
            # get the weather async (if not filled already)
            if not data.get('weather'):
                asyncio.create_task(server.send_to_dcs({"command": "getWeatherInfo"}))
            # get the airbases async (if not filled already)
            if not data.get('airbases'):
                asyncio.create_task(server.send_to_dcs({"command": "getAirbases"}))

        # Get the auto role
        autorole: str | None = server.locals.get(
            'autorole',
            self.bot.locals.get('autorole', {}).get('online')
        )

        # initialize players
        server.afk.clear()
        server.players_by_id.clear()
        tasks = []
        for p in data['players']:
            if p['id'] == 1:
                continue
            player = server.get_player(ucid=p['ucid'])
            if not player:
                player: Player = DataObjectFactory().new(
                    Player, node=server.node, server=server, id=p['id'], name=p['name'], active=p['active'],
                    side=Side(p['side']), ucid=p['ucid'], slot=int(p['slot']), sub_slot=p['sub_slot'],
                    unit_callsign=p['unit_callsign'], unit_name=p['unit_name'], unit_type=p['unit_type'],
                    unit_display_name=p.get('unit_display_name', p['unit_type']), group_id=p['group_id'],
                    group_name=p['group_name'], ipaddr=p.get('ipaddr'))
                server.add_player(player)
                tasks.append(player.prep())
            else:
                tasks.append(player.update(p))
        await asyncio.gather(*tasks)

        for p in data['players']:
            if p['id'] == 1:
                continue
            player = cast(Player, server.get_player(ucid=p['ucid']))
            player.connected = True

            # give the player the autorole
            if player.member and autorole:
                asyncio.create_task(player.add_role(autorole))

            asyncio.create_task(self._upload_user_roles(server, player))

            # initialize AFK check for players on spectators
            afk_config = server.locals.get('afk', {})
            if afk_config and afk_config.get('check_on_join', True) and p['unit_type'] == '?':
                server.afk[player.ucid] = datetime.now(timezone.utc)
                self.log.debug(f"AFK: Player {player.name} on spectators, timer set.")

        # clean up inactive players
        active_ucids = [p['ucid'] for p in data['players'] if p['active']]
        for player in [p for p in server.players.values()]:
            if player.id == 1 or player.ucid in active_ucids:
                continue
            if player.is_connected():
                await self._disconnect(server, player)

        # check if we are idle
        if not server.is_populated():
            server.idle_since = datetime.now(tz=timezone.utc)

        # remove roles
        if autorole:
            role = self.bot.get_role(autorole)
            if role:
                all_members = set(x.member for x in server.players.values() if x.member)
                for member in (set(role.members) - all_members):
                    asyncio.create_task(member.remove_roles(role))

        # Set the status at the latest possible place
        if data['channel'].startswith('sync-'):
            server.status = Status.PAUSED if data['pause'] is True else Status.RUNNING

        # only read resources if they are not set yet
        if not server.resources:
            asyncio.create_task(server.send_to_dcs({"command": "getWarehouseResources"}))
        self.display_mission_embed(server)
        self.display_player_embed(server)

    @event(name="getWeatherInfo")
    async def getWeatherInfo(self, server: Server, data: dict):
        if not server.current_mission:
            self.log.warning("getWeatherInfo received without running mission.")
            return
        server.current_mission.weather = data.get('weather', {})
        server.current_mission.clouds = data.get('clouds', {})
        self.display_mission_embed(server)

    @event(name="getAirbases")
    async def getAirbases(self, server: Server, data: dict):
        if not server.current_mission:
            self.log.warning("getAirbases received without running mission.")
            return
        server.current_mission.airbases = data.get('airbases', [])

        # if missionstats is enabled ...
        mstats: MissionStatistics = cast(MissionStatistics, self.bot.cogs.get('MissionStatistics'))
        if not mstats:
            return

        # ... set the coalitions
        _data = mstats.eventlistener.mission_stats.get(server.name, {})
        if not _data:
            return

        for airbase in server.current_mission.airbases:
            for coalition in [Side.BLUE, Side.RED]:
                if airbase['name'] in _data.get('coalitions', {}).get(coalition.name, {}).get('airbases', []):
                    airbase['coalition'] = coalition.value
                    break
            else:
                airbase['coalition'] = Side.NEUTRAL.value

    @event(name="getWarehouseResources")
    async def getWarehouseResources(self, server: Server, data: dict):
        server.resources = {
            "aircraft": data.get('aircraft'),
            "weapon": data.get('weapon'),
            "liquids": data.get('liquids')
        }

    @event(name="onMissionLoadBegin")
    async def onMissionLoadBegin(self, server: Server, data: dict) -> None:
        server.status = Status.LOADING
        lock_on_load = server.locals.get('lock_on_load', 0)
        if lock_on_load:
            self.log.info("  => Locking server on mission start for {}".format(utils.format_time(lock_on_load)))
            asyncio.create_task(server.lock(_('A new mission is being set up. Try again in a bit.')))
            self.loop.call_later(delay=lock_on_load, callback=partial(asyncio.create_task, server.unlock()))
        self._update_mission(server, data)
        if server.settings:
            self.display_mission_embed(server)
        self.display_player_embed(server)

    @event(name="onMissionLoadEnd")
    async def onMissionLoadEnd(self, server: Server, data: dict) -> None:
        self._update_mission(server, data)
        if not data.get('weather'):
            asyncio.create_task(server.send_to_dcs({"command": "getWeatherInfo"}))
        # get the airbases async (if not filled already)
        if not data.get('airbases'):
            asyncio.create_task(server.send_to_dcs({"command": "getAirbases"}))
        asyncio.create_task(self._update_bans(server))
        self.display_mission_embed(server)

    async def _smooth_pause(self, server: Server, seconds: int):
        if server.current_mission:
            # wait for the server to be initialized correctly
            while server.status == Status.LOADING:
                await asyncio.sleep(1)
            # now do the smooth pause
            self.log.debug(f"Smooth pausing server {server.name} after {seconds}s")
            await server.current_mission.unpause()
            await asyncio.sleep(seconds)
            if server.current_mission and not server.get_active_players():
                await server.current_mission.pause()

    @event(name="onSimulationStart")
    async def onSimulationStart(self, server: Server, _: dict) -> None:
        server.status = Status.PAUSED
        self.restart_pending[server.name] = False
        # If the server is PAUSED and smooth_pause is configured, start it for some seconds and pause it again
        # to let all scripts load properly.
        if server.settings.get('advanced', {}).get('resume_mode', 0) in [0, 2]:
            smooth_pause = server.locals.get('smooth_pause', 0)
            if smooth_pause > 0:
                asyncio.create_task(self._smooth_pause(server, smooth_pause))
        self.display_mission_embed(server)

    @event(name="getMissionUpdate")
    async def getMissionUpdate(self, server: Server, data: dict) -> None:
        if not server.current_mission:
            server.status = Status.STOPPED
            return
        elif data['pause'] and server.status == Status.RUNNING:
            server.status = Status.PAUSED
        elif not data['pause'] and server.status != Status.RUNNING:
            server.status = Status.RUNNING
        server.current_mission.mission_time = data['mission_time']
        server.current_mission.real_time = data['real_time']
        self.display_mission_embed(server)

    @event(name="onMissionRestart")
    async def onMissionRestart(self, server: Server, _data: dict) -> None:
        self.restart_pending[server.name] = True

    @event(name="onSimulationStop")
    async def onSimulationStop(self, server: Server, _data: dict) -> None:
        server.status = Status.STOPPED
        for p in server.get_active_players():
            if server.locals.get('lock_on_load'):
                asyncio.create_task(server.kick(p, reason=_("The server will be locked for a mission restart.")))
            else:
                p.side = Side.NEUTRAL
        self.alert_fired.pop(server.name, None)
        self.display_mission_embed(server)
        self.display_player_embed(server)

    @event(name="onSimulationPause")
    async def onSimulationPause(self, server: Server, _: dict) -> None:
        server.status = Status.PAUSED
        self.display_mission_embed(server)

    @event(name="onSimulationResume")
    async def onSimulationResume(self, server: Server, _: dict) -> None:
        server.status = Status.RUNNING
        self.display_mission_embed(server)

    @event(name="onPlayerConnect")
    async def onPlayerConnect(self, server: Server, data: dict) -> None:
        if data['id'] == 1:
            return

        player = server.get_player(ucid=data['ucid'])
        if not player or player.id == 1:
            player: Player = DataObjectFactory().new(
                Player, node=server.node, server=server, id=data['id'], name=data['name'],
                active=data['active'], side=Side(data['side']), ucid=data['ucid'], ipaddr=data.get('ipaddr'))
            server.add_player(player)
            await player.prep()
        else:
            await player.update(data | {'slot': 0, 'sub_slot': 0})
        player.connected = True

        # if the first player joined, the server is considered non-idle
        if server.idle_since:
            server.idle_since = None
        asyncio.create_task(self._upload_user_roles(server, player))
        if player.watchlist:
            asyncio.create_task(self._watchlist_alert(server, player))
        if player.muted:
            asyncio.create_task(player.mute())

        # check if we've reached the max_threshold
        usage_alarm = server.locals.get('usage_alarm', {})
        mt: int | None = usage_alarm.get('max_threshold')
        if mt and len(server.get_active_players()) == (mt + 1):
            asyncio.create_task(self._threshold_alert(server, usage_alarm))

        # create the pseudo-event "S_EVENT_CONNECT"
        asyncio.create_task(self.bus.send_to_node(
            {
                "command": "onMissionEvent",
                "eventName": "S_EVENT_CONNECT",
                "initiator": {
                    "name": data['name'],
                    "type": "UNIT"
                },
                "comment": "auto-generated",
                "server_name": server.name
            }
        ))
        if 'connect' not in self.get_config(server).get('event_filter', []):
            self.send_dcs_event(server, Side.NEUTRAL, self.EVENT_TEXTS[Side.NEUTRAL]['connect'].format(
                data['name'], server.name))

    @event(name="onPlayerStart")
    async def onPlayerStart(self, server: Server, data: dict) -> None:
        if data['id'] == 1 or 'ucid' not in data:
            return
        messages = server.locals['messages']
        # check if the server only allows linked members to join
        discord_roles: str | list[str] | None = server.locals.get('discord')
        if server.locals.get('force_voice', False) and not discord_roles:
            discord_roles = ['@everyone']
        if discord_roles:
            member = await self.bot.get_member_by_ucid(data['ucid'])
            roles = discord_roles if isinstance(discord_roles, list) else [discord_roles]
            if not member or not utils.check_roles(roles, member):
                asyncio.create_task(server.send_to_dcs({
                    "command": "kick",
                    "id": data['id'],
                    "reason": messages['message_reserved']
                }))
                return

        # create the player object (should have been created through onPlayerConnect already)
        player = server.get_player(ucid=data['ucid'])
        if not player:
            player: Player = DataObjectFactory().new(
                Player, node=server.node, server=server, id=data['id'], name=data['name'],
                active=data['active'], side=Side(data['side']), ucid=data['ucid'], ipaddr=data.get('ipaddr'))
            server.add_player(player)
            await player.prep()
        else:
            await player.update(data | {'slot': 0, 'sub_slot': 0})
        player.connected = True

        # security check, if a banned player somehow managed to get here (should never happen)
        if await self.bus.is_banned(player.ucid, server.name):
            player.banned = True
            asyncio.create_task(server.kick(player, messages['message_ban'].format('n/a')))
            return

        # greet the player
        if not player.member:
            # only warn for unknown users if it is a non-public server and automatch is on
            if self.bot.locals.get('automatch', False) and server.settings.get('password', ''):
                admin_channel = self.bot.get_admin_channel(server)
                if admin_channel:
                    asyncio.create_task(admin_channel.send(
                        f"{server.display_name}: Player {player.display_name} (ucid={player.ucid}) can't be matched "
                        f"to a discord user."))
        else:
            asyncio.create_task(player.sendChatMessage(
                messages['greeting_message_members'].format(player=player, server=server)))
            autorole: str | int | None = server.locals.get(
                'autorole', self.bot.locals.get('autorole', {}).get('online')
            )
            if autorole:
                asyncio.create_task(player.add_role(autorole))
            # check if we need to enforce voice chat usage
            if server.locals.get('force_voice', False):
                # we do not check DCS Admin users
                if not utils.check_roles(self.bot.roles['DCS Admin'], player.member):
                    voice = cast(discord.VoiceChannel, self.bot.get_channel(server.channels.get(Channel.VOICE, -1)))
                    if not voice:
                        self.log.error(
                            f"force_voice is enabled for server {server.name}, but no voice channel is configured!")
                        return
                    if not player.member.voice:
                        asyncio.create_task(server.kick(player, reason=messages['message_no_voice'].format(
                            utils.escape_string(voice.name))))
                        return
                    else:
                        asyncio.create_task(player.member.move_to(voice))

        # add the player to the afk list
        if server.locals.get('afk', {}).get('check_on_join', True):
            server.afk[player.ucid] = datetime.now(timezone.utc)
            self.log.debug(f"AFK: Player {player.name} started, timer set.")
        self.display_mission_embed(server)
        self.display_player_embed(server)

    @event(name="onCensoredPlayerName")
    async def onCensoredPlayerName(self, server: Server, data: dict) -> None:
        admin_channel = self.bot.get_admin_channel(server)
        if not admin_channel:
            return
        if server.locals.get('no_join_with_cursename'):
            message = _("User {} (ucid={})\nRejected due to inappropriate nickname.").format(
                data['name'], data['ucid'])
        else:
            message = _("User {} (ucid={})\nPotentially inappropriate nickname.").format(
                data['name'], data['ucid'])

        view = View(timeout=None)
        button = Button(label="Whitelist", style=ButtonStyle.primary, custom_id=f"whitelist_{data['name']}")
        view.add_item(button)
        button = Button(label="Ban", style=ButtonStyle.red, custom_id=f"ban_profanity_{data['ucid']}|{server.name}")
        view.add_item(button)
        button = Button(label="Kick", style=ButtonStyle.red, custom_id=f"kick_profanity_{data['ucid']}")
        view.add_item(button)
        button = Button(label="Message", style=ButtonStyle.green, custom_id=f"message_profanity_{data['ucid']}")
        view.add_item(button)
        button = Button(label="Cancel", style=ButtonStyle.secondary, custom_id=f"cancel")
        view.add_item(button)
        await admin_channel.send(f"```{message}```", view=view)

    @event(name="onBanReject")
    async def onBanReject(self, server: Server, data: dict) -> None:
        admin_channel = self.bot.get_admin_channel(server)
        if not admin_channel:
            return
        ban = next((x for x in await self.bus.bans() if x['ucid'] == data['ucid']), None)
        embed = discord.Embed(title=_("Banned user rejected"), color=discord.Color.red())
        embed.add_field(name="Name", value=data.get('name', 'n/a'), inline=True)
        embed.add_field(name="UCID", value=data['ucid'], inline=True)
        if ban and ban['discord_id'] != -1:
            embed.add_field(name="Member", value=f"<@{ban['discord_id']}>", inline=True)
        embed.add_field(name="IP", value=utils.hash_ip_addr(data['ipaddr']), inline=False)
        if not ban:
            embed.add_field(name="Reason", value=data['reason'], inline=False)
        else:
            embed.add_field(name="Reason", value=ban['reason'], inline=False)
            embed.add_field(name="Banned by", value=ban['banned_by'], inline=True)
            time_obj = ban['banned_at']
            asof = f'<t:{int(time_obj.timestamp())}>\n({time_obj.strftime("%y-%m-%d %H:%Mz")})'
            embed.add_field(name="Banned at", value=asof, inline=True)
            if ban['banned_until'].year == 9999:
                until = _('never')
            else:
                time_obj = ban['banned_until']
                until = f'<t:{int(time_obj.timestamp())}:R>\n({time_obj.strftime("%y-%m-%d %H:%Mz")})'
            embed.add_field(name="Banned until", value=until, inline=True)

        if not data['reason'].startswith('DGSA'):
            view = View(timeout=None)
            button = Button(label="Unban", style=ButtonStyle.primary,
                            custom_id=f"unban_{data['ucid']}|{server.name}")
            view.add_item(button)
            button = Button(label="Cancel", style=ButtonStyle.secondary, custom_id=f"cancel")
            view.add_item(button)
        else:
            view = None
        await admin_channel.send(embed=embed, view=view)

    @event(name="onBanEvade")
    async def onBanEvade(self, server: Server, data: dict) -> None:
        admin_channel = self.bot.get_admin_channel(server)
        if not admin_channel:
            return

        # read originally banned user
        old = await self.bot.get_member_or_name_by_ucid(data['old_ucid'], verified=True)
        if isinstance(old, discord.Member):
            old_member = old
            old_name = old.display_name
        else:
            old_member = None
            old_name = old

        # read the original ban record
        ban = next((x for x in await self.bus.bans() if x['ucid'] == data['old_ucid']), None)

        embed = discord.Embed(title=_("Possible ban-evasion detected"), color=discord.Color.red())
        embed.add_field(name="Name", value=data.get('name', 'n/a'), inline=True)
        embed.add_field(name="UCID", value=data['ucid'], inline=True)
        member = await self.bot.get_member_by_ucid(data['ucid'], verified=True)
        if member:
            embed.add_field(name="Member", value=member.mention, inline=True)
        else:
            embed.add_field(name="_ _", value="_ _", inline=True)
        embed.add_field(name="Old Name", value=old_name, inline=True)
        embed.add_field(name="Old UCID", value=data['old_ucid'], inline=True)
        if ban:
            if old_member:
                embed.add_field(name="Old Member", value=old_member.mention, inline=True)
            else:
                embed.add_field(name="_ _", value="_ _", inline=True)
        else:
            embed.add_field(name="_ _", value="_ _", inline=True)
        embed.add_field(name="IP", value=data['ipaddr'], inline=False)
        embed.add_field(name="IP Hash", value=utils.hash_ip_addr(data['ipaddr']), inline=False)
        if not ban:
            embed.add_field(name="Reason", value=data['reason'], inline=False)
        else:
            embed.add_field(name="Reason", value=ban['reason'], inline=False)
            embed.add_field(name="Banned by", value=ban['banned_by'], inline=True)
            time_obj = ban['banned_at']
            asof = f'<t:{int(time_obj.timestamp())}>\n({time_obj.strftime("%y-%m-%d %H:%Mz")})'
            embed.add_field(name="Banned at", value=asof, inline=True)
            if ban['banned_until'].year == 9999:
                until = _('never')
            else:
                time_obj = ban['banned_until']
                until = f'<t:{int(time_obj.timestamp())}:R>\n({time_obj.strftime("%y-%m-%d %H:%Mz")})'
            embed.add_field(name="Banned until", value=until, inline=True)

        view = View(timeout=None)
        button = Button(label="Ban", style=ButtonStyle.red, custom_id=f"ban_evade_{data['ucid']}|{server.name}")
        view.add_item(button)
        button = Button(label="Cancel", style=ButtonStyle.secondary, custom_id="cancel")
        view.add_item(button)
        mentions = self.bot.mention_admin(server)
        await admin_channel.send(content=mentions, embed=embed, view=view, delete_after=86400)

    async def _stop_player(self, server: Server, player: Player):
        player.active = False
        server.afk.pop(player.ucid, None)
        self.log.debug(f"AFK: Player {player.name} stopped, timer cleared.")
        # group_id is "" after a coalition change and may be None for a spectator slot
        if isinstance(player.group_id, int) and player.group_id > 0:
            await server.send_to_dcs({
                "command": "deleteMenu",
                "groupID": player.group_id
            })
        # if the last player left, the server is considered idle
        if not server.is_populated():
            server.idle_since = datetime.now(tz=timezone.utc)
            await self.bus.send_to_node({"command": "onServerEmpty", "server_name": server.name})
        if player.member:
            autorole: str | int | None = server.locals.get(
                'autorole', self.bot.locals.get('autorole', {}).get('online')
            )
            if autorole:
                await player.remove_role(autorole)
        # check if we've reached the min_threshold
        usage_alarm = server.locals.get('usage_alarm', {})
        mt: int | None = usage_alarm.get('min_threshold')
        if mt and len(server.get_active_players()) == (mt - 1):
            await self._threshold_alert(server, usage_alarm)
        self.display_mission_embed(server)
        self.display_player_embed(server)

    @event(name="onPlayerStop")
    async def onPlayerStop(self, server: Server, data: dict) -> None:
        if data['id'] == 1 or 'ucid' not in data:
            return
        player = server.get_player(ucid=data['ucid'])
        if player:
            if not self.restart_pending.get(server.name, False):
                await self._disconnect(server, player)
            else:
                await self._stop_player(server, player)

    async def _disconnect(self, server: Server, player: Player | None, on_error: bool = False):
        if not player or player.connected is False:
            return

        try:
            player.connected = False
            # create the pseudo-event "S_EVENT_DISCONNECT"
            asyncio.create_task(self.bus.send_to_node(
                {
                    "command": "onMissionEvent",
                    "eventName": "S_EVENT_DISCONNECT",
                    "initiator": {
                        "name": player.name,
                        "type": "UNIT"
                    },
                    "comment": "auto-generated (network)" if on_error else "auto-generated",
                    "server_name": server.name
                }
            ))
            if 'disconnect' not in self.get_config(server).get('event_filter', []):
                self.send_dcs_event(server, player.side,
                                    self.EVENT_TEXTS[player.side]['disconnect'].format(player.name, server.name))
        finally:
            if player.active:
                await self._stop_player(server, player)

    @event(name="onPlayerDisconnect")
    async def onPlayerDisconnect(self, server: Server, data: dict) -> None:
        player = server.get_player(id=data['id'], active=True)
        if not player:
            return
        await self._disconnect(server, player)

    @event(name="onPlayerChangeSlot")
    async def onPlayerChangeSlot(self, server: Server, data: dict) -> None:
        player = server.get_player(id=data['id'], active=True)
        if not player:
            return

        # Workaround for missing disconnect events
        #if 'side' not in data:
        #    await self._disconnect(server, player)
        #    return

        try:
            # (re-)initialize the AFK timer unless a CA slot is selected
            if data['unit_type'] in ['artillery_commander', 'instructor', 'forward_observer', 'observer']:
                server.afk.pop(player.ucid, None)
                self.log.debug(f"AFK: Player {player.name} joined CA slot, timer not set.")
            # multi-crew slots must not be checked for AFK
            elif data['sub_slot'] > 0:
                server.afk.pop(player.ucid, None)
                self.log.debug(f"AFK: Player {player.name} joined crew slot, timer not set.")
            elif data['slot'] > 0:
                # we can only track BIRTH events if mission stats are enabled
                if self.get_mission_stats(server):
                    # set pending flag, as we have changed the slot
                    player.pending = True
                    self.display_player_embed(server)
                    # and initialize AFK timer
                    afk_config = server.locals.get('afk', {})
                    if afk_config and afk_config.get('check_on_join', True):
                        server.afk[player.ucid] = datetime.now(timezone.utc)
                        self.log.debug(f"AFK: Player {player.name} joined slot, timer set.")
                else:
                    server.afk.pop(player.ucid, None)
                    self.log.debug(f"AFK: Player {player.name} joined coalition, timer not set as mission stats are disabled.")

            if 'change_slot' not in self.get_config(server).get('event_filter', []):
                if data['slot'] != -1:
                    side = Side(data['side'])
                    self.send_dcs_event(
                        server, side, self.EVENT_TEXTS[side]['change_slot'].format(player.side.name,
                        player.name, Side(data['side']).name, data['unit_type'])
                    )
                else:
                    side = player.side
                    self.send_dcs_event(
                        server, side, self.EVENT_TEXTS[side]['spectators'].format(player.name)
                    )
        finally:
            await player.update(data)
            self.display_player_embed(server)

    @event(name="onPlayerChangeCoalition")
    async def onPlayerChangeCoalition(self, server: Server, data: dict) -> None:
        player = server.get_player(id=data['id'], active=True)
        if not player:
            return

        afk_config = server.locals.get('afk', {})
        if afk_config and afk_config.get('check_on_join', True):
            # (re-)initialize the AFK timer
            server.afk[player.ucid] = datetime.now(timezone.utc)
            self.log.debug(f"AFK: Player {player.name} joined coalition, timer set.")

        # reset player
        await player.update(data | {
            "slot": -1,
            "sub_slot": -1,
            "unit_id": 0,
            "unit_type": "?",
            "unit_name": "",
            "unit_display_name": "",
            "unit_callsign": "",
            "group_name": "",
            "group_id": "",
        })
        self.display_player_embed(server)

    @event(name="onGameEvent")
    async def onGameEvent(self, server: Server, data: dict) -> None:
        # ignore game events until the server is not initialized correctly
        if server.status not in [Status.RUNNING, Status.STOPPED]:
            return
        if data['eventName'] in ['mission_end', 'connect', 'change_slot']:  # these events are handled differently
            return
        elif data['eventName'] == 'disconnect':
            if data['arg1'] == 1:
                return
            player = server.get_player(id=data['arg1'], active=True)
            await self._disconnect(server, player, data['arg4'] != 0)
            return

        # check the event filter first
        if data['eventName'] in self.get_config(server).get('event_filter', []):
            return

        if data['eventName'] == 'friendly_fire' and data['arg1'] != data['arg3']:
            player1 = server.get_player(id=data['arg1'])
            player2 = server.get_player(id=data['arg3'])
            # TODO: remove if issue with Forrestal is fixed
            if not player2:
                return
            # filter AI-only events
            if not player1 and not server.locals.get('display_ai_chat', False):
                return
            # TODO: Workaround for DCS bug
            if player1 and player1.side != player2.side:
                return
            side = player1.side if player1 else player2.side if player2 else Side.UNKNOWN
            self.send_dcs_event(server, side, self.EVENT_TEXTS[side][data['eventName']].format(
                ('player ' + player1.name) if player1 else 'AI',
                ('player ' + player2.name) if player2 else 'AI',
                data['arg2'] or 'Cannon/Bomblet')
            )

        elif data['eventName'] == 'self_kill':
            player = server.get_player(id=data['arg1']) if data['arg1'] != -1 else None
            side = player.side if player else Side.UNKNOWN
            if player or server.locals.get('display_ai_chat', False):
                self.send_dcs_event(server, side,
                                    self.EVENT_TEXTS[side][data['eventName']].format(player.name if player else 'AI'))
        elif data['eventName'] == 'kill':
            player1 = server.get_player(id=data['arg1'])
            player2 = server.get_player(id=data['arg4'])
            # filter AI-only events
            if not player1 and not player2 and not server.locals.get('display_ai_chat', False):
                return
            initiator_side = player1.side if player1 else Side(data['arg3'])
            target_side = player2.side if player2 else Side(data['arg6'])
            self.send_dcs_event(server, initiator_side, self.EVENT_TEXTS[initiator_side][data['eventName']].format(
                ('player ' + player1.name) if player1 is not None else 'AI',
                data['arg2'] or 'SCENERY', target_side.name,
                ('player ' + player2.name) if player2 is not None else 'AI',
                data['arg5'] or 'SCENERY', data['arg7'] or 'Cannon/Bomblet'))

            # report teamkills from players to admins (only on public servers)
            if server.is_public() and player1 and player2 and data['arg1'] != data['arg4'] \
                    and initiator_side == target_side:
                # do not report if the punishment plugin is active and teamkills are punished
                if self.bot.cogs.get('Punishment'):
                    _config = self.get_config(server, plugin_name='punishment')
                    if any(x for x in _config.get('penalties', []) if x.get('event', "") == 'kill'):
                       return

                target_name = f"player {player2.display_name}" if player2 else 'an AI'
                message = f"Player {player1.display_name} (ucid={player1.ucid}) team-killed {target_name}."
                # show the server name on central admin channels
                if self.bot.locals.get('channels', {}).get('admin'):
                    message = f"{server.display_name}: " + message
                admin_channel = self.bot.get_admin_channel(server)
                if admin_channel:
                    asyncio.create_task(admin_channel.send(message))

        elif data['eventName'] in ['takeoff', 'landing', 'crash', 'eject', 'pilot_death']:
            player = server.get_player(id=data['arg1'])
            side = player.side if player else Side.UNKNOWN
            if not player and not server.locals.get('display_ai_chat', False):
                return
            if data['eventName'] in ['takeoff', 'landing']:
                self.send_dcs_event(server, side, self.EVENT_TEXTS[side][data['eventName']].format(
                    player.name if player else 'AI', data['arg3'] if len(data['arg3']) > 0 else 'ground')
                )
            else:
                self.send_dcs_event(server, side, self.EVENT_TEXTS[side][data['eventName']].format(
                    player.name if player else 'AI')
                )

    @event(name="onMemberLinked")
    async def onMemberLinked(self, server: Server, data: dict) -> None:
        # as an exception, "server" might be empty here
        if not server:
            return
        player = server.get_player(ucid=data['ucid'])
        if player:
            asyncio.create_task(self._upload_user_roles(server, player))

    @event(name="onMemberUnlinked")
    async def onMemberUnlinked(self, server: Server, data: dict) -> None:
        # as an exception, "server" might be empty here
        if not server:
            return
        player = server.get_player(ucid=data['ucid'])
        if player:
            asyncio.create_task(self._upload_user_roles(server, player))

    @event(name="onPlayerBanned")
    async def onPlayerBanned(self, _server: Server, data: dict) -> None:
        # a scoped ban reaches only the server it names; a bot-wide ban (server_name None) reaches all
        target = data.get('server_name')
        for server in self.bot.servers.values():
            if target is not None and server.name != target:
                continue
            await server.send_to_dcs({
                "command": "ban",
                "ucid": data['ucid'],
                "reason": data['reason'],
                "banned_until": data['banned_until']
            })
            player = server.get_player(ucid=data['ucid'])
            if player:
                player.banned = True

    @event(name="onPlayerUnbanned")
    async def onPlayerUnbanned(self, _server: Server, data: dict) -> None:
        # a scoped unban reaches only the server it names; a bot-wide one (server_name None) reaches all
        target = data.get('server_name')
        for server in self.bot.servers.values():
            if target is not None and server.name != target:
                continue
            await server.send_to_dcs({
                "command": "unban",
                "ucid": data['ucid']
            })
            player = server.get_player(ucid=data['ucid'])
            if player:
                player.banned = False

    @event(name="onMissionEvent")
    async def onMissionEvent(self, server: Server, data: dict) -> None:
        config = self.get_config(server)
        if data['eventName'] == 'S_EVENT_BIRTH':
            player = server.get_player(name=data.get('initiator', {}).get('name'), active=True)
            if not player:
                return

            # remove pending
            player.pending = False
            self.display_player_embed(server)

            # Send ATIS information (if configured)
            place: str | None = data.get('place', {}).get('name')
            if place:
                if server.locals.get('show_atis', False):
                    asyncio.create_task(self.send_atis(server, player, place))

                # (re-)initialize the AFK timer if someone has spawned on an airfield
                if server.locals.get('afk', {}).get('check_on_spawn', False):
                    server.afk[player.ucid] = datetime.now(timezone.utc)
                    self.log.debug(f"AFK: {player.name} spawned on {place} and timer set.")
                else:
                    server.afk.pop(player.ucid, None)
                    self.log.debug(f"AFK: {player.name} spawned on {place} but timer not set.")
            else:
                # airspawns should reset any timer
                server.afk.pop(player.ucid, None)
                self.log.debug(f"AFK: {player.name} spawned in air, timer not set.")

            # Build menu
            menu = await filter_menu(self, read_menu_config(self, server), server, player)
            if menu:
                group_id = data['initiator'].get('group', {}).get('id_')
                if group_id is not None:
                    await server.send_to_dcs({
                        "command": "createMenu",
                        "playerID": player.id,
                        "groupID": group_id,
                        "menu": menu
                    })

        elif data['eventName'] == 'S_EVENT_TAKEOFF':
            player = server.get_player(name=data.get('initiator', {}).get('name'), active=True)
            if not player:
                return
            # clear the AFK timer on takeoff
            server.afk.pop(player.ucid, None)
            self.log.debug(f"AFK: {player.name} took off, timer cleared.")

        elif data['eventName'] == 'S_EVENT_LAND':
            player = server.get_player(name=data.get('initiator', {}).get('name'), active=True)
            if not player:
                return
            # (re-)initialize the AFK timer if someone has landed
            if server.locals.get('afk', {}).get('check_after_landing', False):
                server.afk[player.ucid] = datetime.now(timezone.utc)
                self.log.debug(f"AFK: {player.name} landed, timer set.")

        elif data['eventName'] == 'S_EVENT_PLAYER_ENTER_UNIT':
            player = server.get_player(name=data.get('initiator', {}).get('name'), active=True)
            if not player:
                return

            # remove pending
            player.pending = False
            self.display_player_embed(server)

        elif data['eventName'] == 'S_EVENT_PLAYER_LEAVE_UNIT':
            initiator = data.get('initiator', {})
            if initiator:
                group_id = initiator.get('group', {}).get('id_')
                if group_id is not None:
                    await server.send_to_dcs({
                        "command": "deleteMenu",
                        "groupID": group_id
                    })

        elif data['eventName'] == 'S_EVENT_SHOT' and 'shot' not in config.get('event_filter', []):
            initiator = data.get('initiator', {})
            target = data.get('target', {})
            if not initiator or not target:
                return

            # do not report AI vs. AI
            if not initiator.get('name') and not target.get('name'):
                return

            side = Side(initiator['coalition'])
            try:
                self.send_dcs_event(server, side, self.EVENT_TEXTS[side][data['eventName']].format(
                    (f"player {initiator['name']}" if initiator.get('name') else 'AI'), initiator['unit_type'],
                    Side(target['coalition']).name, (f"player {target['name']}" if target.get('name') else 'AI'),
                    target['unit_type'], data.get('weapon', {}).get('name', 'Gun')))
            except KeyError:
                pass

        elif data['eventName'] == 'S_EVENT_HIT' and 'hit' not in config.get('event_filter', []):
            initiator = data.get('initiator', {})
            target = data.get('target', {})
            if not initiator or not target:
                return

            # do not report AI vs. AI
            if not initiator.get('name') and not target.get('name'):
                return

            side = Side(initiator['coalition'])
            try:
                self.send_dcs_event(server, side, self.EVENT_TEXTS[side][data['eventName']].format(
                    (f"player {initiator['name']}" if initiator.get('name') else 'AI'), initiator['unit_type'],
                    Side(target['coalition']).name, (f"player {target['name']}" if target.get('name') else 'AI'),
                    target['unit_type']))
            except KeyError:
                pass

    async def do_change_mission(self, server: Server, player: Player, params: dict):
        mission_file = params.get('mission_file')
        if not mission_file or not isinstance(mission_file, str):
            self.log.error("Error in menu configuration. No mission_file provided or mission_file is no string!")
            return
        mission_file = os.path.expandvars(mission_file)
        if not os.path.isabs(mission_file):
            mission_file = os.path.join(await server.get_missions_dir(), mission_file)
        if not mission_file:
            mission_list = await server.getMissionList()
            mission_id: int | None = params.get('mission_id')
            if mission_id:
                mission_file = mission_list[int(mission_id) - 1]
            else:
                await player.sendChatMessage(_("Wrong menu configuration. "
                                               "Neither mission_file nor mission_id are specified."))
                return
        message = params.get('message', 'Server is going to load mission {} now!')
        await server.sendPopupMessage(Coalition.ALL, message.format(os.path.basename(mission_file)[:-4]))
        use_orig = params.get('use_orig', True)
        if params.get('run_extensions', False):
            mission_file = await server.apply_mission_changes(mission_file, use_orig=use_orig)
            use_orig = False
        presets: list | None = params.get('presets')
        if presets:
            mission_file = await server.modifyMission(
                mission_file, [utils.get_preset(self.node, x) for x in presets], use_orig
            )
        await server.loadMission(mission_file, modify_mission=False, use_orig=False)

    @event(name="changeMission")
    async def changeMission(self, server: Server, data: dict) -> None:
        params = data.get('params', {})
        player = server.get_player(id=data['from'])
        if player:
            asyncio.create_task(self.do_change_mission(server, player, params))

    @chat_command(name='pause', help='pause the mission', roles=['DCS Admin', 'GameMaster'])
    async def pause(self, server: Server, player: Player, _params: list[str]):
        if server.status == Status.PAUSED:
            await player.sendChatMessage("Mission is paused already.")
        else:
            asyncio.create_task(server.current_mission.pause())
            await player.sendChatMessage("Mission paused.")

    @chat_command(name='unpause', help='unpause the mission', roles=['DCS Admin', 'GameMaster'])
    async def unpause(self, server: Server, player: Player, _params: list[str]):
        if server.status == Status.RUNNING:
            await player.sendChatMessage("Mission is running already.")
        else:
            asyncio.create_task(server.current_mission.unpause())
            await player.sendChatMessage("Mission unpaused.")

    async def send_atis(self, server: Server, player: Player, name: str) -> bool:
        airbase = next((
            x for x in server.current_mission.airbases
            if (name.casefold() in x['name'].casefold()) or (name.upper() == x.get('code', x.get('type')))), None)

        if not airbase:
            airbase = await server.send_to_dcs_sync({
                "command": "getAirbase",
                "name": name
            })

        if airbase and 'position' in airbase:
            response = await server.send_to_dcs_sync({
                "command": "getWeatherInfo",
                "x": airbase['position']['x'],
                "y": airbase['position']['y'],
                "z": airbase['position']['z']
            })
            report = Report(self.bot, self.plugin_name, 'atis-ingame.json')
            env = await report.render(airbase=airbase, data=response, server=server)
            message = utils.embed_to_simpletext(env.embed)
            await player.sendUserMessage(message, 30)
            return True

        return False

    @chat_command(name="atis", usage="<airport>", help="display ATIS information")
    async def atis(self, server: Server, player: Player, params: list[str]):
        if len(params) == 0:
            await player.sendChatMessage("Usage: {prefix}{command} <airbase/code>".format(
                prefix=self.prefix, command=self.atis.name))
            return
        name = ' '.join(params)
        if not await self.send_atis(server, player, name):
            await player.sendChatMessage(f"No ATIS information found for {name}.")

    @chat_command(name="restart", roles=['DCS Admin'], usage="[time]", help="restart the running mission")
    async def restart(self, server: Server, player: Player, params: list[str]):
        try:
            delay = int(params[0]) if len(params) > 0 else 0
            if delay > 0:
                message = f'!!! Server will be restarted in {utils.format_time(delay)}!!!'
            else:
                message = '!!! Server will be restarted NOW !!!'
            await server.sendPopupMessage(Coalition.ALL, message)
            asyncio.create_task(server.current_mission.restart())
        except ValueError:
            await player.sendChatMessage(f"Wrong time: {params[0]}")

    @chat_command(name="list", roles=['DCS Admin'], help="lists available missions")
    async def _list(self, server: Server, player: Player, _: list[str]):
        missions = await server.getMissionList()
        message = 'The following missions are available:\n'
        for i in range(0, len(missions)):
            mission = missions[i]
            mission = mission[(mission.rfind(os.path.sep) + 1):-4]
            message += f"{i + 1} {mission}\n"
        message += f"\nUse {self.prefix}{self.load.name} <number> to load that mission"
        await player.sendUserMessage(message, 30)

    @chat_command(name="load", roles=['DCS Admin'], usage="<number>", help="load a specific mission")
    async def load(self, server: Server, player: Player, params: list[str]):
        if not params or not params[0].isnumeric():
            await player.sendChatMessage(f"Usage: {self.prefix}{self.load.name} <number>")
            return
        asyncio.create_task(server.loadMission(int(params[0])))

    @chat_command(name="ban", roles=['DCS Admin'], usage="<name> [reason]", help="ban a user for 3 days")
    async def ban(self, server: Server, player: Player, params: list[str]):
        async def do_ban(delinquent: Player, reason: str) -> None:
            """One ban row per covered server, all sharing one timestamp so they group as one ban."""
            stamp = datetime.now(tz=timezone.utc)
            for target in _ban_targets(server, self.bus.servers) or [None]:
                await self.bus.ban(delinquent.ucid, player.name, reason, 3,
                                   server_name=target, banned_at=stamp)

        await self._handle_command(server, player, params, self.ban.name, lambda delinquent, reason: (
            do_ban(delinquent, reason),
            f'User {delinquent.display_name} banned for 3 days'))

    @chat_command(name="kick", roles=['DCS Admin'], usage="<name> [reason]", help="kick a user")
    async def kick(self, server: Server, player: Player, params: list[str]):
        await self._handle_command(server, player, params, self.kick.name, lambda delinquent, reason: (
            server.kick(delinquent, reason),
            f'User {delinquent.display_name} kicked'))

    @chat_command(name="spec", roles=['DCS Admin'], usage="<name> [reason]", help="moves a user to spectators")
    async def spec(self, server: Server, player: Player, params: list[str]):
        await self._handle_command(server, player, params, self.spec.name, lambda delinquent, reason: (
            server.move_to_spectators(delinquent, reason),
            f'User {delinquent.display_name} moved to spectators'))

    @chat_command(name="mute", roles=['DCS Admin'], usage="<name>", help="mutes a user")
    async def mute(self, server: Server, player: Player, params: list[str]):
        await self._handle_command(server, player, params, self.spec.name, lambda delinquent, reason: (
            delinquent.mute(),
            f'User {delinquent.display_name} muted'))

    @chat_command(name="unmute", roles=['DCS Admin'], usage="<name>", help="unmutes a user")
    async def unmute(self, server: Server, player: Player, params: list[str]):
        await self._handle_command(server, player, params, self.spec.name, lambda delinquent, reason: (
            delinquent.unmute(),
            f'User {delinquent.display_name} unmuted'))

    async def _handle_command(self, server: Server, player: Player, params: list[str],
                              cmd: str, action: Callable[[Player, str], tuple[Coroutine, str]]):
        if not params:
            await player.sendChatMessage(
                f"Usage: {self.prefix}{cmd} <name> [reason]")
            return

        params = shlex.split(' '.join(params))
        name = params[0]
        reason = ' '.join(params[1:]) if len(params) > 1 else 'n/a'

        delinquent = server.get_player(name=name, active=True)
        if not delinquent:
            await player.sendChatMessage(f'Player {name} not found. Use "" around names with blanks.')
            return

        do_action, audit_msg = action(delinquent, reason)
        await do_action
        action_description = ' '.join(audit_msg.split()[2:])

        await player.sendChatMessage(audit_msg)
        await self.bot.audit(f'Player {delinquent.display_name} {action_description}' +
                             (f' with reason "{reason}".' if reason != 'n/a' else '.'),
                             user=player.member or player.ucid)

    @chat_command(name="linkme", usage="<token>", help="link your user to Discord")
    async def linkme(self, server: Server, player: Player, params: list[str]):
        if not params:
            await player.sendChatMessage(
                f"Usage: {self.prefix}{self.linkme.name} token\nYou get the token with /linkme in our Discord.")
            return

        token = params[0]
        async with self.apool.connection() as conn:
            cursor = await conn.execute('SELECT discord_id FROM players WHERE ucid = %s', (token,))
            row = await cursor.fetchone()
            if not row or len(token) > 4:
                await player.sendChatMessage('Invalid token.')
                admin_channel = self.bot.get_admin_channel(server)
                if admin_channel:
                    await admin_channel.send(
                        f'Player {player.display_name} (ucid={player.ucid}) entered a non-existent linking token.')
                return
            discord_id = row[0]
        member = await self.bot.get_member(discord_id)
        if not member:
            await player.sendChatMessage("Your discord user was not found. Please use /linkme again in Discord.")
            return
        # link the user
        player.member = member
        player.verified = True
        async with self.apool.connection() as conn:
            # now check if there was an old validated mapping for this discord_id (meaning the UCID has changed)
            cursor = await conn.execute("SELECT ucid FROM players WHERE discord_id = %s and ucid != %s",
                                        (discord_id, player.ucid))
            row = await cursor.fetchone()
            if row:
                old_ucid = row[0]
                await cursor.execute("UPDATE players SET discord_id = -1, manual = FALSE WHERE ucid = %s",
                                     (old_ucid, ))
                for plugin in self.bot.cogs.values():  # type: Plugin
                    await plugin.update_ucid(conn, old_ucid, player.ucid)
                await self.bot.audit(f'updated their UCID from {old_ucid} to {player.ucid}.',
                                     user=player.member)
                await player.sendChatMessage('Your account has been updated.')
                # unlink the member from the old ucid
                await self.bus.send_to_node({
                    "command": "rpc",
                    "service": "ServiceBus",
                    "method": "propagate_event",
                    "params": {
                        "command": "onMemberUnlinked",
                        "server": server.name,
                        "data": {
                            "ucid": old_ucid,
                            "discord_id": discord_id
                        }
                    }
                })
            else:
                await self.bot.audit(f'self-linked to DCS user "{player.display_name}" (ucid={player.ucid}).',
                                     user=player.member)
                await player.sendChatMessage('Your account has been linked.')

        await self.bus.send_to_node({
            "command": "rpc",
            "service": "ServiceBus",
            "method": "propagate_event",
            "params": {
                "command": "onMemberLinked",
                "server": server.name,
                "data": {
                    "ucid": player.ucid,
                    "discord_id": player.member.id
                }
            }
        })

        # If autorole is enabled, give the user the respective role:
        autorole = self.bot.locals.get('autorole', {}).get('linked')
        if autorole:
            await player.add_role(autorole)

    @chat_command(name="911", usage="<message>", help="send an alert to admins (misuse will be punished!)")
    async def call911(self, server: Server, player: Player, params: list[str]):
        if not params:
            await player.sendChatMessage(f"Usage: {self.prefix}{self.call911.name} <message>")
            return
        mentions = ''.join([self.bot.get_role(role).mention for role in self.bot.roles['DCS Admin']])
        message = ' '.join(params)
        embed = discord.Embed(title='MAYDAY // 911 Call', colour=discord.Color.blue())
        embed.set_image(url="https://media.tenor.com/pDRfpNAXfmcAAAAC/despicable-me-minions.gif")
        embed.description = message
        embed.add_field(name="Server", value=server.name, inline=False)
        embed.add_field(name="Player", value=player.name)
        embed.add_field(name="UCID", value=player.ucid)
        await self.bot.get_admin_channel(server).send(mentions, embed=embed)

    @chat_command(name="preset", aliases=["presets"], roles=['DCS Admin'], usage="<preset>",
                  help="load a specific weather preset")
    async def preset(self, server: Server, player: Player, params: list[str]):
        async def change_preset(preset_name: str):
            preset = utils.get_preset(self.node, preset_name)
            if ('fog' in preset and
                    (preset['fog'].get('mode') == "manual" or all(isinstance(x, int) for x in preset['fog'].keys()))):
                preset['fog'].pop('mode', None)
                await server.send_to_dcs_sync(
                    {
                        'command': 'setFogAnimation',
                        'values': [
                            (key, value["visibility"], value["thickness"])
                            for key, value in preset['fog'].items()
                        ]
                    })
            else:
                filename = await server.get_current_mission_file()
                if not server.locals.get('mission_rewrite', True):
                    await server.stop()
                new_filename = await server.modifyMission(filename, preset)
                if new_filename != filename:
                    await server.replaceMission(int(server.settings['listStartIndex']), new_filename)
                    await server.loadMission(new_filename, modify_mission=False, use_orig=False)
                else:
                    await server.restart(modify_mission=False)
                if server.status == Status.STOPPED:
                    await server.start()
            await self.bot.audit(f"changed preset to {preset_name}", server=server, user=player.ucid)

        presets = list(utils.get_presets(self.node))
        if presets:
            if not params:
                message = 'The following presets are available:\n'
                for idx, preset in enumerate(presets):
                    message += f"{idx + 1} {preset}\n"
                message += f"\nUse {self.prefix}preset <number> to load that preset " \
                           f"(mission might be restarted!)"
                await player.sendUserMessage(message, 30)
            else:
                if params[0].isnumeric():
                    n = int(params[0]) - 1
                    asyncio.create_task(change_preset(presets[n]))
                else:
                    asyncio.create_task(change_preset(params[0]))
        else:
            await player.sendChatMessage(f"There are no presets available to select.")
