import aiohttp
import asyncio
import certifi
import ctypes
import discord
import json
import luadata
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET

from core import utils, Server, get_translation, InstallException, PortType, Port, InstallableExtension, Status
from discord.ext import tasks
from extensions.srs import SRS
from packaging.version import parse, InvalidVersion
from typing import cast
from typing_extensions import override
from watchdog.events import FileSystemEventHandler, FileSystemEvent
from watchdog.observers import Observer

_ = get_translation(__name__.split('.')[1])

# old feed: LotAtc 2.x packages (download/packages/Updates.xml)
UPDATER_CODE = '4dctdtna'
# new feed: LotAtc 3.x packages (download/v3/softs/public/windows/Updates.xml)
UPDATER_CODE_V3 = 'ytaazeke'
MISSION_SCRIPTING = """
-- LotAtc Link automatic install
do local f = lfs.writedir().."Mods/services/LotAtc/lua utils/lotatcMissionServer.lua" if lfs.attributes(f) then local ok, err = pcall(dofile, f) if not ok then env.error("LotAtc Link: "..tostring(err)) end end end
-- End
"""
MISSION_SCRIPTING_PATTERN = 'Mods/services/LotAtc/lua utils/lotatcMissionServer.lua'
PACKAGE_PATTERN = re.compile(r'^com\.lotatc\.server\.server\d+$')


def parse_feed_version(xml_text: str) -> str | None:
    """The newest LotAtc server package version in one updater feed, or None when absent."""
    root = ET.fromstring(xml_text)
    versions = []
    for package in root.findall('.//PackageUpdate'):
        name = package.find('Name')
        if name is None or not name.text or not PACKAGE_PATTERN.match(name.text.strip()):
            continue
        version = package.find('Version')
        if version is None or not version.text or not version.text.strip():
            continue
        try:
            parse(version.text.strip())
        except InvalidVersion:
            continue
        versions.append(version.text.strip())
    return max(versions, key=parse) if versions else None


def is_prerelease(version: str) -> bool:
    """True for the 4th-component channels 2xx (beta) and 3xx (release candidate)."""
    parts = parse(version).release
    return len(parts) >= 4 and parts[3] // 100 in (2, 3)


def installed_major(version: str | None) -> int | None:
    """The major number of the installed base version, or None when unknown/unparseable."""
    if not version:
        return None
    try:
        release = parse(version).release
    except InvalidVersion:
        return None
    return release[0] if release else None


def pick_latest_version(candidates: list[tuple[str, bool]], *, beta: bool, major: int) -> str | None:
    """The highest candidate of the installed major; pre-releases only qualify when beta is enabled."""
    eligible = []
    for version, prerelease in candidates:
        parsed = parse(version)
        if not parsed.release or parsed.release[0] != major:
            continue
        if prerelease and not beta:
            continue
        eligible.append((parsed, version))
    return max(eligible)[1] if eligible else None

__all__ = [
    "LotAtc"
]


class LotAtc(InstallableExtension, FileSystemEventHandler):
    _ports: dict[int, str] = {}
    _json_ports: dict[int, str] = {}
    _lock = asyncio.Lock()

    NODES_CONFIG_DICT = {
        "installation": {
            "type": str,
            "label": _("LotAtc Installation"),
            "placeholder": _("Path to LotAtc installation"),
            "required": True,
            "default": os.path.join('%ProgramFiles%', 'LotAtc')
        },
        "beta": {
            "type": bool,
            "label": _("Use Beta"),
            "default": False
        },
        "autoupdate": {
            "type": bool,
            "label": _("Auto-update LotAtc"),
            "default": True
        }
    }

    CONFIG_DICT = {
        "port": {
            "type": int,
            "label": _("LotAtc Port"),
            "placeholder": _("Unique port number for LotAtc"),
            "required": True,
            "default": 10310
        },
        "jsonserver_port": {
            "type": int,
            "label": _("JSON Server Port"),
            "placeholder": _("Unique port number for LotAtc"),
            "required": False,
            "default": 8081
        },
        "host": {
            "type": str,
            "label": _("Hostname Override"),
            "placeholder": _("Put your DNS name in here, if you have one"),
            "required": False,
        },
        "autoupdate": {
            "type": bool,
            "label": _("Auto-update LotAtc"),
            "default": True
        },
        "show_passwords": {
            "type": bool,
            "label": _("Show passwords"),
            "default": True
        }
    }

    def __init__(self, server: Server, config: dict):
        self.home = os.path.join(server.instance.home, 'Mods', 'Services', 'LotAtc')
        super().__init__(server, config)
        self.observer: Observer | None = None
        self.gcis = {
            "blue": {},
            "red": {}
        }
        # A threading exit hook, not atexit: threading._shutdown() joins the observer's non-daemon
        # threads BEFORE it runs the atexit handlers, so an atexit stopper is reached only after
        # the join that is waiting for it — the process then never exits.
        threading._register_atexit(self.stop_observer)  # type: ignore[attr-defined]

    @override
    def load_config(self) -> dict:
        cfg = {}
        # the mod is not installed into this instance yet; install() loads the config afterwards
        if not os.path.exists(self.home):
            return cfg
        # fix a potentially missing config.lua
        config_path = os.path.join(self.home, 'config.lua')
        if not os.path.exists(config_path):
            major_version, _ = self.get_inst_version()
            from_path = os.path.join(self.get_inst_path(), 'server', major_version)
            origin = os.path.join(from_path, 'Mods', 'services', 'LotAtc', 'config.lua')
            if not os.path.exists(origin):
                self.log.error(f"{self.name}: Installation Error - Missing {origin}!")
                return cfg
            shutil.copy2(origin, config_path)
        for path in [os.path.join(self.home, 'config.lua'), os.path.join(self.home, 'config.custom.lua')]:
            try:
                with open(path, mode='r', encoding='utf-8') as file:
                    content = file.read()
                content = content.replace('lotatc_inst.options', 'cfg')
                cfg |= luadata.unserialize(content)
            except FileNotFoundError:
                pass
            except Exception:
                self.log.error(f"{self.name}: Error while parsing {path}!", exc_info=True)
        return cfg

    def get_inst_path(self) -> str:
        inst_path = os.path.join(
            os.path.expandvars(self.config.get('installation', os.path.join('%ProgramFiles%', 'LotAtc'))))
        return inst_path

    @override
    async def prepare(self) -> bool:
        await self.update_instance(False)
        config = self.config.copy()
        config.pop('installation', None)
        config.pop('enabled', None)
        config.pop('show_passwords', None)
        config.pop('host', None)
        config.pop('autoupdate', None)
        config.pop('beta', None)

        # create the default config
        config['dedicated_mode'] = True
        config['dump_json_stats'] = True
        extension = cast(SRS, self.server.extensions.get('SRS'))
        if extension:
            # set SRS config
            config['srs_path'] = extension.get_inst_path()
            config['srs_server'] = '127.0.0.1'
            srs_port = extension.config.get('port', extension.locals['Server Settings']['SERVER_PORT'])
            config['srs_server_port'] = srs_port
            srs_transponder_port = extension.config.get('lotatc_export_port',
                                                        extension.locals['General Settings'].get('LOTATC_EXPORT_PORT',
                                                                                                 10712))
            if srs_transponder_port:
                config['srs_use_transponder'] = True
                config['srs_transponder_port'] = srs_transponder_port

        if len(config):
            self.locals = self.locals | config
            path = os.path.join(self.home, 'config.custom.lua')
            with open(path, mode='wb') as outfile:
                outfile.write((f"lotatc_inst.options = " + luadata.serialize(self.locals, indent='\t',
                                                                             indent_level=0)).encode('utf-8'))
            self.log.debug(f"  => New {path} written.")

        port = self.locals.get('port', 10310)
        if type(self)._ports.get(port, self.server.name) != self.server.name:
            self.log.error(
                f"  => {self.server.name}: {self.name} port {port} already in use by server {type(self)._ports[port]}!")
            return False
        else:
            type(self)._ports[port] = self.server.name

        if self.locals.get('use_jsonserver', False):
            json_port = self.locals.get('jsonserver_port', 8081)
            if type(self)._json_ports.get(json_port, self.server.name) != self.server.name:
                self.log.error(
                    f"  => {self.server.name}: {self.name} jsonserver_port {json_port} already in use by "
                    f"server {type(self)._json_ports[json_port]}!")
                return False

            type(self)._json_ports[json_port] = self.server.name
            filename = os.path.join(self.node.installation, 'Scripts', 'MissionScripting.lua')
            with open(filename, mode='r', encoding='utf-8') as infile:
                orig = infile.readlines()
            update_needed = True
            start = -1
            for idx, line in enumerate(orig):
                if "dofile('Scripts/ScriptingSystem.lua')" in line:
                    start = idx
                elif MISSION_SCRIPTING_PATTERN in line:
                    update_needed = False

            if update_needed:
                orig.insert(start + 1, MISSION_SCRIPTING + "\n")
                with open(filename, mode='w', encoding='utf-8') as outfile:
                    outfile.writelines(orig)
                self.log.info(f"  => {self.name}: MissionScripting.lua amended.")

        return await super().prepare()

    # File Event Handlers
    def process_stats_file(self, path: str):
        try:
            with open(path, mode='r', encoding='utf-8') as stats:
                stats = json.load(stats)
                gcis = {
                    "blue": {},
                    "red": {}
                }
                for coalition in ['blue', 'red']:
                    gcis[coalition] = {x['name']: x['ip'] for x in stats.get('clients', {}).get(coalition, [])}
                    added = {k: v for k, v in gcis[coalition].items() if k not in self.gcis[coalition]}
                    for name, ip in added.items():
                        match = re.search(r'\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b', ip)
                        asyncio.run_coroutine_threadsafe(self.bus.send_to_node({
                            "command": "onGCIJoin",
                            "server_name": self.server.name,
                            "coalition": coalition,
                            "name": name,
                            "ipaddr": match.group()
                        }), self.loop)
                    removed = {k: v for k, v in self.gcis[coalition].items() if k not in gcis[coalition]}
                    for name in removed.keys():
                        asyncio.run_coroutine_threadsafe(self.bus.send_to_node({
                            "command": "onGCILeave",
                            "server_name": self.server.name,
                            "coalition": coalition,
                            "name": name
                        }), self.loop)
                self.gcis = gcis
        except PermissionError:
            pass
        except Exception as ex:
            self.log.exception(ex)
            pass

    @override
    def on_moved(self, event: FileSystemEvent):
        self.process_stats_file(event.dest_path)

    @override
    @property
    def version(self) -> str | None:
        return utils.get_windows_version(os.path.join(self.home, r'bin', 'lotatc.dll'))

    @override
    async def render(self, param: dict | None = None) -> dict:
        if not self.locals:
            raise NotImplementedError()

        ret = await super().render(param)
        host = self.config.get('host', self.node.public_ip)
        value = f"{host}:{self.locals.get('port', 10310)}"
        show_passwords = self.config.get('show_passwords', True)
        blue = self.locals.get('blue_password', '')
        red = self.locals.get('red_password', '')
        if show_passwords and (blue or red):
            value += f"\n🔹 Pass: {blue}\n🔸 Pass: {red}"
        return ret | {
            "value": value
        }

    @override
    async def render_public(self, param: dict | None = None) -> dict:
        """The address line only; ``withheld`` counts the password lines left out."""
        if not self.locals:
            raise NotImplementedError()

        ret = await super().render_public(param)
        host = self.config.get('host', self.node.public_ip)
        value = f"{host}:{self.locals.get('port', 10310)}"
        withheld = sum(1 for key in ('blue_password', 'red_password') if self.locals.get(key))
        return ret | {
            "value": value,
            "withheld": withheld
        }

    @override
    def is_installed(self) -> bool:
        return os.path.exists(os.path.join(self.home, 'bin', 'lotatc.dll'))

    @override
    async def startup(self, *, quiet: bool = False) -> bool:
        path = os.path.join(self.home, 'stats.json')
        if os.path.exists(path):
            self.process_stats_file(path)
        self.observer = Observer()
        self.observer.schedule(self, path=self.home)
        self.observer.start()
        return await super().startup()

    def stop_observer(self):
        if self.observer:
            self.observer.stop()
            self.observer.join(timeout=10)
            self.observer = None

    async def _shutdown(self):
        super().shutdown()

    @override
    def shutdown(self, *, quiet: bool = False) -> bool:
        self.stop_observer()
        self.loop.create_task(self._shutdown())
        return True

    @override
    def is_running(self) -> bool:
        return self.observer is not None

    def get_inst_version(self) -> tuple[str, str]:
        path = os.path.join(self.get_inst_path(), 'server')
        versions = os.listdir(path)
        major_version = max(versions, key=parse)
        path = os.path.join(path, major_version, 'Mods', 'services', 'LotAtc', 'bin')
        version = utils.get_windows_version(os.path.join(path, 'LotAtc.dll'))
        return major_version, version

    @override
    async def get_latest_version(self) -> str | None:
        installed = self.get_inst_version()[1]
        major = installed_major(installed)
        # an unknown installed base selects nothing: stay on the installed version
        if major is None:
            return installed
        candidates: list[tuple[str, bool]] = []
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(
                ssl=ssl.create_default_context(cafile=certifi.where()))) as session:
            for code in (UPDATER_CODE, UPDATER_CODE_V3):
                try:
                    async with session.get(f"https://tinyurl.com/{code}", proxy=self.node.proxy,
                                           proxy_auth=self.node.proxy_auth) as response:
                        if response.status not in [200, 302]:
                            continue
                        version = parse_feed_version(await response.text(encoding='utf-8'))
                except Exception as ex:
                    self.log.debug(f"LotAtc update feed {code} skipped: {ex}")
                    continue
                if version:
                    candidates.append((version, is_prerelease(version)))
        latest = pick_latest_version(candidates, beta=bool(self.config.get('beta', False)), major=major)
        if latest is not None:
            return latest
        return installed

    def do_update(self):
        cwd = self.get_inst_path()
        exe_path = os.path.join(cwd, 'LotAtc_updater.exe')
        args = ['-c', 'up']
        if sys.platform == 'win32':
            # noinspection PyUnresolvedReferences
            ctypes.windll.shell32.ShellExecuteW(
                None, "runas", exe_path, ' '.join(args), None, 1)
        else:
            subprocess.run([exe_path] + args, cwd=cwd, shell=False, stderr=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL)

    async def update_instance(self, force: bool) -> bool:
        major_version, version = self.get_inst_version()
        if version != self.version:
            if force or self.config.get('autoupdate', False):
                if await self.uninstall():
                    return await self.install(version)
                return False
            else:
                self.log.warning(f"  => {self.name}: Instance {self.server.instance.name} is running version "
                                 f"{self.version}, where {version} is available!")
        return False

    @override
    async def update(self, version: str | None = None) -> bool:
        async with self._lock:
            available = await self.get_latest_version()
            if available != version:
                raise InstallException(f"LotAtc {version} is not available!")

            installed = self.get_inst_version()[1]
            # update the base installation of LotAtc
            if available != installed:
                await asyncio.to_thread(self.do_update)
                installed = self.get_inst_version()[1]

        # update the mod
        if self.server.status not in [Status.RUNNING, Status.PAUSED]:
            if installed != self.version:
                return await self.update_instance(True)
            self.log.debug(f"  => {self.name}: Instance {self.server.instance.name} is already up to date.")
            return True
        return False

    @override
    async def install(self, version: str | None = None) -> bool:
        major_version, _ = self.get_inst_version()
        from_path = os.path.join(self.get_inst_path(), 'server', major_version)
        shutil.copytree(from_path, self.server.instance.home, dirs_exist_ok=True)
        self.locals = self.load_config()
        self.log.info(f"  => {self.name} {self.version} installed into instance {self.server.instance.name}.")
        return True

    @override
    async def uninstall(self) -> bool:
        major_version, _ = self.get_inst_version()
        version = self.version
        from_path = os.path.join(self.get_inst_path(), 'server', major_version)
        for root, dirs, files in os.walk(from_path, topdown=False):
            for name in files:
                file_x = os.path.join(root, name)
                file_y = file_x.replace(from_path, self.server.instance.home)
                if os.path.exists(file_y) and not utils.is_junction(file_y):
                    os.remove(file_y)
            for name in dirs:
                dir_x = os.path.join(root, name)
                dir_y = dir_x.replace(from_path, self.server.instance.home)
                if os.path.exists(dir_y) and not utils.is_junction(dir_y):
                    try:
                        os.rmdir(dir_y)  # only removes empty directories
                    except OSError:
                        pass  # directory is not empty
        self.log.info(f"  => {self.name} {version} uninstalled from instance {self.server.instance.name}.")
        return True

    @tasks.loop(minutes=30)
    async def schedule(self):
        if not self.config.get('autoupdate', False):
            return
        try:
            version = await self.get_latest_version()
            if version != self.get_inst_version()[1]:
                self.log.info(f"A new LotAtc update is available. Updating to version {version} ...")
                await asyncio.to_thread(self.do_update)
                if version != self.get_inst_version()[1]:
                    self.log.error(f"LotAtc update failed: {self.get_inst_version()[1]} is not the expected version {version}!")
                    return

                self.log.info("LotAtc installation updated.")
                await self.bot.audit(message=f"{self.name} updated to version {version} on node {self.node.name}.")
                config = self.config.get('announce')
                if config:
                    servers = []
                    for instance in self.node.instances.values():
                        if (instance.locals.get('extensions', {}).get(self.name) and
                                instance.locals['extensions'][self.name].get('autoupdate', True)):
                            servers.append(instance.server.display_name)
                    embed = discord.Embed(
                        colour=discord.Colour.blue(),
                        title=config.get(
                            'title', 'LotAtc has been updated to version {}!').format(version),
                        url="https://www.lotatc.com/changelog.html#{}".format(version.replace('.', '')))
                    embed.set_thumbnail(url="https://www.lotatc.com/signature.png")
                    embed.description = config.get('description',
                                                   'The following servers will be updated on the next restart:')
                    embed.add_field(name=_('Server'),
                                    value='\n'.join([f'- {x}' for x in servers]), inline=False)
                    embed.set_footer(
                        text=config.get('footer', 'Please make sure you update your LotAtc client also!'))
                    params = {}
                    if 'mention' in config:
                        params['mention'] = config['mention']
                    await self.bot.send_message(channel=config['channel'], embed=dict(embed.to_dict()), **params)
        except Exception as ex:
            self.log.error(f"LotAtc update failed: {ex}")

    @override
    def get_ports(self) -> dict[str, Port]:
        return {
            "LotAtc": Port(self.locals.get('port', 10310), PortType.TCP, public=True),
            "LotAtc JSON Server Port": Port(self.locals.get('lotatc_inst.options', {}).get('jsonserver_port', 8081), PortType.TCP)
        } if self.enabled else {}

    @override
    def is_available(self) -> bool:
        return os.path.exists(self.get_inst_path())

    @override
    def rename_server(self, old_name: str, new_name: str):
        for port, server_name in type(self)._ports.items():
            if server_name == old_name:
                type(self)._ports[port] = new_name
                break
        for port, server_name in type(self)._json_ports.items():
            if server_name == old_name:
                type(self)._json_ports[port] = new_name
                break
