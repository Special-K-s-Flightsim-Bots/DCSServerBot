import asyncio
import os

from collections.abc import Mapping
from core import const, report, Status, Server, utils, ServiceRegistry, Plugin, Side, cache_with_expiration
from datetime import datetime, timedelta, timezone
from pathlib import Path
from services.bot import BotService
from typing import cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

STATUS_IMG = {
    Status.LOADING:
        'https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/loading_256.png?raw=true',
    Status.PAUSED:
        'https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/pause_256.png?raw=true',
    Status.RUNNING:
        'https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/play_256.png?raw=true',
    Status.STOPPED:
        'https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/stop_256.png?raw=true',
    Status.SHUTTING_DOWN:
        'https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/shutting_down_256.png?raw=true',
    Status.SHUTDOWN:
        'https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/development/images/shutdown_256.png?raw=true',
    Status.UNREGISTERED:
        'https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/development/images/unregistered_256.png?raw=true'
}


def site_link(config_dir, server) -> str | None:
    """The server's public-site address, or ``None`` when the site is off or not addressable.

    Reads the node's own configuration: ``auth.public_base_url`` and ``frontend: true`` in
    ``services/webservice.yaml``, then the first enabled site whose membership rule carries this
    server. The target is that site's base URL: the root for the root site, ``/<slug>/`` for a
    group site. Any failure answers ``None`` so the embed renders as it does without a public site.
    """
    try:
        from core.utils.yaml_helper import new_yaml
        from services.webservice.sites import load_sites

        if not config_dir:
            return None
        path = Path(config_dir) / "services" / "webservice.yaml"
        if not path.is_file():
            return None
        document = new_yaml().load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(document, Mapping):
            return None
        block = document.get("DEFAULT")
        if not isinstance(block, Mapping):
            return None
        auth = block.get("auth")
        origin = auth.get("public_base_url") if isinstance(auth, Mapping) else None
        origin = str(origin or "").strip().rstrip("/")
        parts = urlsplit(origin)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return None
        if block.get("frontend") is not True:
            return None
        catalog = load_sites(block, config_dir=config_dir)
        name = str(getattr(server, "name", "") or "")
        for site in catalog.sites:
            if not site.enabled:
                continue
            if name not in site.members({name: server}):
                continue
            return f"{origin}{site.prefix}/"
        return None
    except Exception:
        return None


class Init(report.EmbedElement):
    async def render(self, server: Server):
        num_players = len(server.get_active_players())
        author_args = {}
        url = site_link(self.node.config_dir, server)
        if url is not None:
            author_args['url'] = url
        self.embed.set_author(
            name=f"{server.name} [{num_players}/{utils.player_slots(server.settings.get('maxPlayers', 16))}]",
            icon_url=STATUS_IMG[server.status], **author_args)
        if server.status in [Status.PAUSED, Status.RUNNING] and server.current_mission:
            self.embed.description = f"Mission: \"{server.current_mission.display_name}\""
        else:
            mission_file = await server.get_current_mission_file()
            if mission_file:
                mission_file = utils.escape_string(os.path.basename(mission_file)[:-4])
            else:
                mission_file = server.status.value
            self.embed.description = f"_{mission_file}_"
        self.embed.set_footer(text='')


class ServerInfo(report.EmbedElement):

    async def render(self, server: Server, show_password: bool | None = True, host: str | None = None,):
        if not server.locals.get('show_passwords', True):
            show_password = False
        name = value = ""
        if server.node.public_ip:
            name = "Server-IP / Port"
            value = f"{host or server.node.public_ip}:{server.settings.get('port', 10308)}"
        if server.settings.get('password', ''):
            if value:
                value += '\n\n**Password**\n'
            else:
                name = "Password"
            value += f"{server.settings['password']}" if show_password else r'\*\*\*\*\*\*\*\*'
        self.add_field(name=name, value=value)
        if server.current_mission:
            value = server.current_mission.map
            if not server.locals.get('coalitions'):
                blue = len(server.get_active_players(side=Side.BLUE))
                red = len(server.get_active_players(side=Side.RED))
                value += "\n\n**Slots**\n"
                if server.current_mission.num_slots_blue:
                    value += f"🔹Used: {blue} / {server.current_mission.num_slots_blue}\n"
                if server.current_mission.num_slots_red:
                    value += f"🔸Used: {red} / {server.current_mission.num_slots_red}"
            else:
                value += "\n\n**Coalitions**\nYes"
            self.add_field(name='Map', value=value)

            uptime = int(server.current_mission.mission_time)
            if isinstance(server.current_mission.date, datetime):
                date = server.current_mission.date.timestamp()
                real_time = date + server.current_mission.start_time + uptime
                value = str(datetime.fromtimestamp(real_time))
            else:
                value = '{} {}'.format(server.current_mission.date,
                                       timedelta(seconds=server.current_mission.start_time + uptime))

            if server.restart_time and not server.maintenance:
                value += (f"\n\n**Runtime\t|\tRestart**\n"
                          f"{timedelta(seconds=uptime)}\t|\t<t:{int(server.restart_time.timestamp())}:R>")
            else:
                value += f"\n\n**Runtime**\n{timedelta(seconds=uptime)}"
            self.add_field(name='Date / Time in Mission', value=value)

        # add a ruler at the bottom
        await report.Ruler(self.env).render()

        if server.maintenance:
            footer = 'SERVER IS IN MAINTENANCE MODE, SCHEDULER WILL NOT WORK!\n\n'
        else:
            footer = ''
        if server.node.dcs_version:
            footer += f'DCS {server.node.dcs_version} | DCSServerBot {self.node.bot_version}.{self.node.sub_version}'
        self.embed.set_footer(text=footer)


@cache_with_expiration(expiration=300)
async def get_visibility(server: Server) -> int:
    try:
        ret = await server.send_to_dcs_sync({
            "command": "getFog"
        })
        if ret.get('visibility') is not None:
            return int(ret['visibility'])
    except (TimeoutError, asyncio.TimeoutError):
        pass
    return 0


class WeatherInfo(report.EmbedElement):

    async def render(self, server: Server):
        if server.current_mission and server.current_mission.weather:
            weather = server.current_mission.weather
            value = f"{weather['season']['temperature']:.1f} °C"
            value += "\n\n**QNH (QFF)**\n{:.2f} inHg\n{} hPa".format(
                weather['qnh'] * const.MMHG_IN_INHG, int(weather['qnh'] * const.MMHG_IN_HPA))
            self.add_field(name='Temperature', value=value)
            clouds = server.current_mission.clouds
            if clouds:
                if 'preset' in clouds:
                    value = clouds['preset']['readableName'][5:].split('\n')[0].replace('/', '/\n')
                    value += f"\n\n**Cloudbase**\n{int(clouds['base'] * const.METER_IN_FEET + 0.5):,} ft"
                elif 'density' in clouds and clouds['density'] == 0:
                    value = "Clear"
                else:
                    value = "Dynamic"
                    value += ("\n\n**Cloudbase**\n"
                              "Base:\u2002\u2002\u2002\u2002 {:,} ft\nDensity:\u2002\u2002 {}/10\nThickness: {:,} ft"
                              ).format(int(clouds['base'] * const.METER_IN_FEET + 0.5),
                                       clouds['density'],
                                       int(clouds['thickness'] * const.METER_IN_FEET + 0.5))
                self.add_field(name='Clouds', value=value)
            else:
                self.add_field(name='Weather', value='Dynamic\n**Clouds**\nn/a')

            visibility = weather['visibility']['distance']
            if server.status == Status.RUNNING:
                visibility = (await get_visibility(server)) or visibility
            value = "{:,} m / {:.2f} SM".format(int(visibility), visibility / const.METERS_IN_SM) \
                if visibility < 30000 else "10 km / 6 SM (+)"
            value += ("\n\n**Wind**\n"
                      "\u2002Ground: {}° / {} kts\n\u20026600 ft: {}° / {} kts\n26000 ft: {}° / {} kts").format(
                int(weather['wind']['atGround']['dir'] + 180) % 360,
                int(weather['wind']['atGround']['speed'] * const.METER_PER_SECOND_IN_KNOTS + 0.5),
                int(weather['wind']['at2000']['dir'] + 180) % 360,
                int(weather['wind']['at2000']['speed'] * const.METER_PER_SECOND_IN_KNOTS + 0.5),
                int(weather['wind']['at8000']['dir'] + 180) % 360,
                int(weather['wind']['at8000']['speed'] * const.METER_PER_SECOND_IN_KNOTS + 0.5))
            self.add_field(name='Visibility', value=value)

            # add a ruler at the bottom
            await report.Ruler(self.env).render()


class IntegrityCheck(report.EmbedElement):

    async def render(self, server: Server):
        values = []
        if not server.settings.get('advanced', {}).get('allow_trial_only_clients', False):
            values.append("No Trial Clients")
        if server.settings.get('require_pure_clients', True):
            values.append("Pure Clients Required")
        if server.settings.get('require_pure_scripts', False):
            values.append("Pure Scripts Required")
        if server.settings.get('require_pure_models', True):
            values.append("Pure Models Required")
        if server.settings.get('require_pure_textures', True):
            values.append("Pure Textures Required")
        if values:
            self.add_field(name='Client Limits', value='\n'.join([f":shield: {x}" for x in values]))


class ExtensionsInfo(report.EmbedElement):

    async def render(self, server: Server):
        extensions = await server.render_extensions() if server.status in [Status.RUNNING, Status.PAUSED] else None
        # we don't have any extensions loaded (yet)
        if not extensions:
            return
        footer = self.embed.footer.text or ''
        for ext in extensions:
            self.add_field(name=ext['name'], value=ext['value'])
        footer += "".join([
            f" | {ext['name']} v{ext['version']}" for ext in extensions if ext.get('version', 'n/a') != 'n/a'
        ])
        self.embed.set_footer(text=footer)
        # add a ruler at the bottom
        await report.Ruler(self.env).render()


class ScheduleInfo(report.EmbedElement):

    async def render(self, server: Server):
        bot = ServiceRegistry.get(BotService).bot
        scheduler: Plugin = cast(Plugin, bot.cogs.get('Scheduler'))
        if not scheduler:
            return
        config = scheduler.get_config(server)
        if not config.get('schedule') or config.get('schedule', {'00-24': 'YYYYYYY'}) == {'00-24': 'YYYYYYY'}:
            return
        self.add_field(name="This server runs on the following schedule:", value='_ _', inline=False)
        value = ''
        now = datetime.now()
        tz = ZoneInfo(config['timezone']) if 'timezone' in config else now.astimezone().tzinfo
        for period, daystate in config['schedule'].items():
            for c in daystate:
                if c == 'Y':
                    value += '✅|'
                elif c == 'N':
                    value += '❌|'
                elif c == 'P':
                    value += '☑️|'
            value += '\n'
        now = now.replace(tzinfo=tz)
        hours, rem = divmod(tz.utcoffset(now).total_seconds(), 3600)
        minutes, _ = divmod(rem, 60)
        if hours == 0 and minutes == 0:
            name = 'Time (UTC)'
        else:
            sign = '+' if hours >= 0 else '-'
            name = f'Time (UTC{sign}{int(abs(hours)):02d}:{int(minutes):02d})'
        self.add_field(name=name, value='\n'.join([x for x in config['schedule'].keys() if x != 'timezone']))
        self.add_field(name='🇲|🇹|🇼|🇹|🇫|🇸|🇸', value=value)
        self.add_field(name='_ _', value='✅ = Server running\n'
                                         '❌ = Server not running\n'
                                         '☑️ = Server shuts down without players')
        # add a ruler at the bottom
        await report.Ruler(self.env).render()


class Footer(report.EmbedElement):
    async def render(self, server: Server):
        text = self.embed.footer.text or ''
        cloud = self.bot.get_cog('Cloud')
        img = None
        if cloud:
            config = cloud.get_config()
            if config.get('dcs-ban', False):
                img = "https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/development/images/dgsa.png?raw=true"
            if config.get('token'):
                text += "\nThis server participates in global cloud statistics."
        text += f'\n\nLast updated: {datetime.now(timezone.utc):%y-%m-%d %H:%M:%S UTC}'
        self.embed.set_footer(text=text, icon_url=img)


class All(report.EmbedElement):
    async def render(self):
        num = 0
        for server in self.bot.servers.values():
            while server.status == Status.UNREGISTERED:
                await asyncio.sleep(1)
            if server.status == Status.SHUTDOWN:
                continue
            name = f"{server.name} [{len(server.players)}/{utils.player_slots(server.settings.get('maxPlayers', 16))}]"
            value = f"IP/Port:  {server.node.public_ip}:{server.settings.get('port', 10308)}\n"
            if server.current_mission:
                value += f"Mission:  {server.current_mission.name}\n"
                value += f"Uptime:   {utils.convert_time(int(server.current_mission.mission_time))}\n"
            if server.restart_time and not server.maintenance:
                restart_in = int((server.restart_time - datetime.now(timezone.utc)).total_seconds())
                value += f"Restart:  in {utils.format_time(restart_in)}\n"
            if server.settings.get('password', ''):
                name = '🔐 ' + name
                value += f"Password: {server.settings['password']}"
            else:
                name = '🔓 ' + name
            self.add_field(name=name, value=f"```{value}```", inline=False)
            num += 1
        if num == 0:
            self.add_field(name="_ _", value="There are currently no servers running.")
