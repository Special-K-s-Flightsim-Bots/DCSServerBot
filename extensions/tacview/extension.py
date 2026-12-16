import aiofiles
import asyncio
import os
import re
import shutil
import sys

from core import (utils, Server, get_translation, InstallException, DISCORD_FILE_SIZE_LIMIT, Status,
                  PortType, Port, InstallableExtension)
from datetime import datetime
from core.tacview import RealtimeClient
from packaging.version import parse
from typing import Any, Callable
from typing_extensions import override

_ = get_translation(__name__.split('.')[1])

TACVIEW_DEFAULT_DIR = os.path.normpath(os.path.expandvars(os.path.join('%USERPROFILE%', 'Documents', 'Tacview')))
TACVIEW_EXPORT_LINE = "local Tacviewlfs=require('lfs');dofile(Tacviewlfs.writedir()..'Scripts/TacviewGameExport.lua')"
TACVIEW_PATTERN_MATCH = r'Successfully saved \[(?P<filename>.*?\.acmi)\]'

#: seconds to wait for the host's first telemetry line before a recording is called a failure
RECORDING_START_TIMEOUT = 10.0

#: option names whose value is masked in the log line; the options dict still gets the real value
SECRET_OPTIONS = frozenset({
    'tacviewRealTimeTelemetryPassword',
    'tacviewRemoteControlPassword',
})

__all__ = [
    "Tacview",
    "TACVIEW_DEFAULT_DIR"
]


class Tacview(InstallableExtension):
    _rtt_ports: dict[int, str] = dict()
    _rcp_ports: dict[int, str] = dict()

    NODE_CONFIG_DICT = {
        "installation": {
            "type": str,
            "label": "Installation Path",
            "placeholder": "Path to Tacview installation",
            "default": r"%ProgramFiles(x86)%\Tacview",
            "required": False
        },
        "tacviewExportPath": {
            "type": str,
            "label": "Export Path",
            "placeholder": "Path to Tacview export",
            "default": TACVIEW_DEFAULT_DIR,
            "required": False
        }
    }

    CONFIG_DICT = {
        "tacviewRealTimeTelemetryPort": {
            "type": int,
            "label": _("Tacview Port"),
            "placeholder": _("Unique port number for Tacview"),
            "required": True,
            "default": 42674
        },
        "tacviewRealTimeTelemetryPassword": {
            "type": str,
            "label": _("Tacview Password"),
            "placeholder": _("Password for Tacview"),
            "default": ""
        },
        "tacviewRemoteControlPort": {
            "type": int,
            "label": _("Remote Control Port"),
            "placeholder": _("Unique port number for remote control"),
            "default": 42675
        },
        "tacviewRemoteControlPassword": {
            "type": str,
            "label": _("Remote Control Password"),
            "placeholder": _("Password for remote control"),
            "default": ""
        },
        "tacviewPlaybackDelay": {
            "type": int,
            "label": _("Playback Delay"),
            "placeholder": _("Playback delay time"),
            "required": True,
            "default": 0
        }
    }

    def __init__(self, server: Server, config: dict):
        super().__init__(server, config)
        self.log_pos = -1
        self.exp = re.compile(TACVIEW_PATTERN_MATCH)
        self._inst_path = None
        self.stop_event = asyncio.Event()
        self.stopped = asyncio.Event()
        self.recorder: RealtimeClient | None = None
        self.record_task: asyncio.Task | None = None
        self.record_path: str | None = None

    @override
    async def startup(self, *, quiet: bool = False) -> bool:
        self.stop_event.clear()
        self.stopped.clear()
        for worker in self.background_workers():
            asyncio.create_task(worker())

        return await super().startup()

    def background_workers(self) -> list[Callable[[], Any]]:
        """The workers this configuration asks for.

        ``alternate_recording`` and ``target`` are independent: the first writes the ACMI while the
        mission runs, the second copies the file DCS exports when the mission stops. A server that
        wants both records live and still gets its copy.
        """
        workers: list[Callable[[], Any]] = []
        if self.config.get('alternate_recording', False):
            workers.append(self._start_auto_recording)
        if self.config.get('target'):
            workers.append(self.check_log)
        return workers

    async def _stop_recording_quietly(self) -> None:
        """Stop the recorder if one is running. A recorder that never started is not an error."""
        if not self.recorder:
            return
        try:
            await self.stop_recording()
        except RuntimeError:
            pass

    async def _start_auto_recording(self) -> None:
        """Start the recording ``alternate_recording`` asks for — and log the outcome either way.

        This runs as a fire-and-forget task, so an exception raised in it would otherwise surface
        only as "Task exception was never retrieved", hours after the recording should have begun.
        One line at the start says the recorder is live, one at a failure says why it is not.
        """
        mission = utils.slugify(getattr(self.server.current_mission, 'name', None) or 'mission')
        filename = "Tacview-{}-DCS-Host-{}.acmi".format(
            datetime.now().strftime("%Y%m%d-%H%M%S"), mission)
        try:
            await self.start_recording(filename)
        except Exception as ex:
            self.log.error(f"Tacview recording could not start: {ex}", exc_info=True)
        else:
            self.log.info(f"Tacview recording started: {self.record_path}")

    async def _shutdown(self):
        await self.stopped.wait()
        super().shutdown()

    @override
    def shutdown(self, *, quiet: bool = False) -> bool:
        handled = False
        if self.config.get('alternate_recording', False):
            self.loop.create_task(self._stop_recording_quietly())
            handled = True
        if self.config.get('target'):
            self.loop.create_task(self._shutdown())
            self.stop_event.set()
            handled = True
        return True if handled else super().shutdown()

    @override
    def load_config(self) -> dict:
        if self.server.options['plugins']:
            options = self.server.options['plugins']
        else:
            options = {}
        if 'Tacview' not in options:
            options['Tacview'] = {
                "tacviewAutoDiscardFlights": 10,
                "tacviewDebugMode": 0,
                "tacviewExportPath": "",
                "tacviewFlightDataRecordingEnabled": True,
                "tacviewModuleEnabled": True,
                "tacviewMultiplayerFlightsAsClient": 2,
                "tacviewMultiplayerFlightsAsHost": 2,
                "tacviewRealTimeTelemetryEnabled": True,
                "tacviewRealTimeTelemetryPassword": "",
                "tacviewRealTimeTelemetryPort": "42674",
                "tacviewRemoteControlEnabled": False,
                "tacviewRemoteControlPassword": "",
                "tacviewRemoteControlPort": "42675",
                "tacviewSinglePlayerFlights": 2,
                "tacviewTerrainExport": 0
            }
            self.server.options['plugins'] = options
        return options['Tacview']

    def set_option(self, options: dict, name: str, value: Any, default: Any | None = None) -> bool:
        if options['Tacview'].get(name, default) != value:
            options['Tacview'][name] = value
            logged = '***' if name in SECRET_OPTIONS else value
            self.log.info(f'  => {self.server.name}: Setting ["{name}"] = {logged}')
            return True
        return False

    @override
    async def prepare(self) -> bool:
        options = self.server.options['plugins']
        dirty = False

        dirty |= self.set_option(options, 'tacviewModuleEnabled', self.config.get('enabled', True))
        # parse other settings
        for name, value in self.config.items():
            if not name.startswith('tacview'):
                continue
            if name == 'tacviewExportPath':
                path = os.path.normpath(os.path.expandvars(self.config['tacviewExportPath'])) or TACVIEW_DEFAULT_DIR
                os.makedirs(path, exist_ok=True)
                dirty |= self.set_option(options, name, path)
            # Unbelievable but true. Tacview can only work with strings as ports.
            elif name in ['tacviewRealTimeTelemetryPort', 'tacviewRemoteControlPort']:
                dirty |= self.set_option(options, name, str(value))
            else:
                dirty |= self.set_option(options, name, value)

        if parse(self.version) < parse('1.9.5') and options['Tacview'].get('tacviewPlaybackDelay', 0) == 0:
            self.log.warning(
                f'  => {self.server.name}: tacviewPlaybackDelay is not set, you might see performance issues!')
        elif int(options['Tacview'].get('tacviewDataCaptureMode', 8)) == 1:
            self.log.warning(
                f'  => {self.server.name}: tacviewDataCaptureMode is set to 1, you might see performance issues!')

        if dirty:
            self.server.options['plugins'] = options
            self.locals = options['Tacview']
        rtt_port = int(self.locals.get('tacviewRealTimeTelemetryPort', 42674))
        if type(self)._rtt_ports.get(rtt_port, self.server.name) != self.server.name:
            self.log.error(f"  =>  {self.server.name}: tacviewRealTimeTelemetryPort {rtt_port} already in use by "
                           f"server {type(self)._rtt_ports[rtt_port]}!")
            return False
        type(self)._rtt_ports[rtt_port] = self.server.name
        rcp_port = int(self.locals.get('tacviewRemoteControlPort', 42675))
        if type(self)._rcp_ports.get(rcp_port, self.server.name) != self.server.name:
            self.log.error(f"  =>  {self.server.name}: tacviewRemoteControlPort {rcp_port} already in use by "
                           f"server {type(self)._rcp_ports[rcp_port]}!")
            return False
        type(self)._rcp_ports[rcp_port] = self.server.name

        # ensure firewall rules
        return await super().prepare()

    @override
    @property
    def version(self) -> str | None:
        tv_dll = os.path.join(self.server.instance.home, r'Mods\tech\Tacview\bin\tacview.dll')
        dks_dll = os.path.join(self.server.instance.home, r'Mods\tech\Tacview\bin\tacview_real.dll')
        if os.path.exists(dks_dll):
            return utils.get_windows_version(dks_dll)
        elif os.path.exists(tv_dll):
            return utils.get_windows_version(tv_dll)
        else:
            return None

    def get_inst_path(self) -> str:
        if not self._inst_path:
            if self.config.get('installation'):
                self._inst_path = os.path.join(os.path.expandvars(self.config.get('installation')))
                if not os.path.exists(self._inst_path):
                    raise InstallException(
                        f"The {self.name} installation dir could not be found at {self.config.get('installation')}!")
            elif sys.platform == 'win32':
                try:
                    import winreg

                    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", 0)
                    path = winreg.QueryValueEx(key, 'SteamPath')[0]
                    self._inst_path = os.path.join(path, 'steamapps', 'common', 'Tacview')
                    if not os.path.exists(self._inst_path):
                        self._inst_path = None
                except FileNotFoundError:
                    pass
            if not self._inst_path:
                self._inst_path = os.path.join(os.path.expandvars('%ProgramFiles(x86)%'), 'Tacview')
                if not os.path.exists(self._inst_path):
                    raise InstallException(f"Can't detect the {self.name} installation dir, "
                                           "please specify it manually in your nodes.yaml!")
        return self._inst_path

    @override
    async def render(self, param: dict | None = None) -> dict:
        if not self.locals:
            raise NotImplementedError()

        ret = await super().render(param)
        if not self.locals.get('tacviewModuleEnabled', True):
            value = 'disabled'
        else:
            show_passwords = self.config.get('show_passwords', True)
            host = self.config.get('host', self.node.public_ip)
            value = ''
            if self.locals.get('tacviewRealTimeTelemetryEnabled', True):
                value += f"- {host}:{self.locals.get('tacviewRealTimeTelemetryPort', 42674)}\n"
                if show_passwords and self.locals.get('tacviewRealTimeTelemetryPassword'):
                    value += f"- Password: {self.locals['tacviewRealTimeTelemetryPassword']}\n"
            if int(self.locals.get('tacviewPlaybackDelay', 0)) > 0:
                value += f"- Delay: {utils.format_time(self.locals['tacviewPlaybackDelay'])}\n"
            if self.locals.get('tacviewRemoteControlEnabled', False):
                value += f"**Remote Ctrl [{self.locals.get('tacviewRemoteControlPort', 42675)}]**\n"
                if show_passwords and self.locals.get('tacviewRemoteControlPassword'):
                    value += f"- Password: {self.locals['tacviewRemoteControlPassword']}\n"
            if len(value) == 0:
                value = 'enabled'
        return ret | {
            "value": value
        }

    @override
    async def render_public(self, param: dict | None = None) -> dict:
        """The address/status lines only; ``withheld`` counts the password lines left out."""
        if not self.locals:
            raise NotImplementedError()

        ret = await super().render_public(param)
        withheld = 0
        if not self.locals.get('tacviewModuleEnabled', True):
            value = 'disabled'
        else:
            host = self.config.get('host', self.node.public_ip)
            value = ''
            if self.locals.get('tacviewRealTimeTelemetryEnabled', True):
                value += f"- {host}:{self.locals.get('tacviewRealTimeTelemetryPort', 42674)}\n"
                withheld += 1 if self.locals.get('tacviewRealTimeTelemetryPassword') else 0
            if int(self.locals.get('tacviewPlaybackDelay', 0)) > 0:
                value += f"- Delay: {utils.format_time(self.locals['tacviewPlaybackDelay'])}\n"
            if self.locals.get('tacviewRemoteControlEnabled', False):
                value += f"**Remote Ctrl [{self.locals.get('tacviewRemoteControlPort', 42675)}]**\n"
                withheld += 1 if self.locals.get('tacviewRemoteControlPassword') else 0
            if len(value) == 0:
                value = 'enabled'
        return ret | {
            "value": value,
            "withheld": withheld
        }

    @override
    def is_available(self) -> bool:
        return self.get_inst_path() is not None

    @override
    def is_installed(self) -> bool:
        base_dir = self.server.instance.home
        dll_installed = os.path.exists(os.path.join(base_dir, r'Mods\tech\Tacview\bin\tacview.dll'))
        exports_installed = (os.path.exists(os.path.join(base_dir, r'Scripts\TacviewGameExport.lua')) &
                             os.path.exists(os.path.join(base_dir, r'Scripts\Export.lua')))
        if exports_installed:
            with open(os.path.join(base_dir, 'Scripts', 'Export.lua'), mode='r', encoding='utf-8') as file:
                for line in file.readlines():
                    # search for the line Tacview put in the Export.lua
                    if line == TACVIEW_EXPORT_LINE:
                        break
                    # we found it, it might still be wrong
                    elif not line.strip().startswith('--') and 'TacviewGameExport.lua'.casefold() in line.casefold():
                        break
                else:
                    exports_installed = False
        if not dll_installed or not exports_installed:
            self.log.error(f"  => {self.server.name}: Can't load extension, Tacview not correctly installed.")
            return False
        return True

    async def check_log(self):
        try:
            logfile = os.path.expandvars(
                self.config.get('log', os.path.join(self.server.instance.home, 'Logs', 'dcs.log'))
            )
            while not (self.stop_event.is_set() and self.server.status not in [Status.SHUTDOWN, Status.STOPPED]):
                try:
                    while not os.path.exists(logfile):
                        self.log_pos = 0
                        await asyncio.sleep(1)
                    async with (aiofiles.open(logfile, mode='r', encoding='utf-8', errors='ignore') as file):
                        max_pos = os.fstat(file.fileno()).st_size
                        # initial start or no new data, continue
                        if self.log_pos == -1 or max_pos == self.log_pos:
                            self.log_pos = max_pos
                            await asyncio.sleep(1)
                            continue
                        # if the logfile was rotated, seek to the beginning of the file
                        elif max_pos < self.log_pos:
                            self.log_pos = 0

                        self.log_pos = await file.seek(self.log_pos, 0)
                        lines = await file.readlines()
                        for line in lines:
                            if 'End of flight data recorder.' in line or '=== Log closed.' in line:
                                self.log_pos = -1
                                return
                            match = self.exp.search(line)
                            if match:
                                self.log.debug("TACVIEW pattern found.")
                                asyncio.create_task(self.send_tacview_file(match.group('filename')))
                                if self.stop_event.is_set():
                                    return
                        self.log_pos = await file.tell()
                except Exception as ex:
                    self.log.exception(ex)
        finally:
            self.log.debug("TACVIEW check_log() stopped.")
            self.stopped.set()

    async def send_tacview_file(self, filename: str):
        # wait 60 seconds for the file to appear
        for i in range(0, 60):
            if os.path.exists(filename):
                break
            await asyncio.sleep(1)
        else:
            self.log.warning(f"Can't find TACVIEW file {filename} after 1 min of waiting.")
            return

        target = self.config['target']
        if target.startswith('<'):
            if os.path.getsize(filename) > DISCORD_FILE_SIZE_LIMIT:
                self.log.warning(f"Can't upload, TACVIEW file {filename} too large!")
                return
            try:
                await self.bot.send_message(
                    channel=int(target[4:-1]),
                    content=_("Tacview file for server {}").format(self.server.name),
                    server=self.server,
                    filename=filename
                )
                self.log.debug(f"TACVIEW file {filename} uploaded.")
            except AttributeError:
                self.log.warning(f"Can't upload TACVIEW file {filename}, "
                                 f"channel {target[4:-1]} incorrect!")
            except Exception as ex:
                self.log.warning(f"Can't upload TACVIEW file {filename}: {ex}!")
        else:
            try:
                target_path = os.path.expandvars(utils.format_string(target, server=self.server))
                shutil.copy2(filename, target_path)
                self.log.debug(f"TACVIEW file {filename} copied to {target_path}")
            except Exception:
                self.log.warning(f"Can't upload TACVIEW file {filename} to {target}: ", exc_info=True)

    async def start_recording(self, filename: str):
        if self.recorder:
            raise RuntimeError("Tacview recording already running!")

        self.record_path = os.path.join(self.locals.get('tacviewExportPath', TACVIEW_DEFAULT_DIR),
                                        filename)
        self.recorder = RealtimeClient(
            host="127.0.0.1",
            port=int(self.locals.get('tacviewRealTimeTelemetryPort', 42674)),
            password=self.locals.get('tacviewRealTimeTelemetryPassword') or None,
            client_name="Recorder"
        )
        try:
            await self.recorder.connect()
        except Exception:
            # a refused connection must not leave a recorder that makes the next attempt answer
            # "already running"
            await self.recorder.close()
            self.recorder = None
            raise
        self.record_task = asyncio.create_task(self.recorder.record(self.record_path))
        # the recording is on disk once the host's first line arrives, which is what the old
        # recorder waited for too; a host that never sends one must not leave the command hanging
        try:
            await asyncio.wait_for(self.recorder.recording_started.wait(),
                                   timeout=RECORDING_START_TIMEOUT)
        except asyncio.TimeoutError:
            await self.recorder.close()
            task, self.record_task = self.record_task, None
            self.recorder = None
            self.record_path = None
            if task:
                await asyncio.wait({task}, timeout=5)
            raise RuntimeError("Tacview sent no telemetry stream - is real-time telemetry enabled?")

    async def stop_recording(self) -> str:
        if not self.recorder or not self.record_path:
            raise RuntimeError("Tacview recording not running!")

        client, self.recorder = self.recorder, None
        path, self.record_path = self.record_path, None
        task, self.record_task = self.record_task, None
        await client.close()
        if task:
            await asyncio.wait({task}, timeout=10)
        if self.config.get('target') and path and os.path.exists(path):
            asyncio.create_task(self.send_tacview_file(path))
        return path

    async def get_latest_version(self) -> str | None:
        if not self.get_inst_path():
            self.log.error("You need to specify an installation path for Tacview!")
            return None
        path = os.path.join(self.get_inst_path(), 'DCS', 'Mods', 'tech', 'Tacview', 'bin')
        return utils.get_windows_version(os.path.join(path, 'tacview.dll'))

    @override
    async def install(self, version: str | None = None) -> bool:
        def ignore_funct(dirname, filenames) -> list[str]:
            ignored = []
            for item in filenames:
                path = os.path.join(dirname, item)
                relpath = os.path.relpath(path, from_path)
                if relpath == 'Scripts\\Export.lua':
                    ignored.append(item)
            return ignored

        if not self.get_inst_path():
            self.log.error("You need to specify an installation path for Tacview!")
            return False
        from_path = os.path.join(self.get_inst_path(), 'DCS')
        shutil.copytree(from_path, self.server.instance.home, dirs_exist_ok=True, ignore=ignore_funct)
        export_file = os.path.join(self.server.instance.home, 'Scripts', 'Export.lua')
        try:
            async with aiofiles.open(export_file, mode='r', encoding='utf-8') as infile:
                lines = await infile.readlines()
        except FileNotFoundError:
            lines = []
        for line in lines:
            if TACVIEW_EXPORT_LINE in line:
                break
        else:
            lines.append(TACVIEW_EXPORT_LINE + '\n')
            async with aiofiles.open(export_file, mode='w', encoding='utf-8') as outfile:
                await outfile.writelines(lines)
        # load the configuration
        self.locals = self.load_config()
        options = self.server.options['plugins']
        if self.set_option(options, 'tacviewModuleEnabled', self.config.get('enabled', True)):
            self.server.options['plugins'] = options
        self.locals = options['Tacview']
        self.log.info(f"  => {self.name} {self.version} installed into instance {self.server.instance.name}.")
        return True

    @override
    async def uninstall(self) -> bool:
        if not self.get_inst_path():
            self.log.error("You need to specify an installation path for Tacview!")
            return False
        version = self.version
        from_path = os.path.join(self.get_inst_path(), 'DCS')
        export_file = os.path.normpath(os.path.join(self.server.instance.home, 'Scripts', 'Export.lua'))
        for root, dirs, files in os.walk(from_path, topdown=False):
            for name in files:
                file_x = os.path.join(root, name)
                file_y = file_x.replace(from_path, self.server.instance.home)
                if os.path.normpath(file_y) == export_file:
                    continue
                if os.path.exists(file_y) and not utils.is_junction(file_y):
                    os.remove(file_y)
            for name in dirs:
                dir_x = os.path.join(root, name)
                dir_y = dir_x.replace(from_path, self.server.instance.home)
                if os.path.exists(dir_y) and not utils.is_junction(dir_y):
                    try:
                        os.rmdir(dir_y)  # only removes empty directories
                    except OSError:
                        pass  # the directory is not empty
        # rewrite / remove the export.lua file
        if os.path.exists(export_file):
            async with aiofiles.open(export_file, mode='r', encoding='utf-8') as infile:
                lines = await infile.readlines()
            lines_to_keep = [line for line in lines if 'TacviewGameExport' not in line and line.strip()]
            if lines_to_keep:
                async with aiofiles.open(export_file, mode='w', encoding='utf-8') as outfile:
                    await outfile.writelines(lines_to_keep)
            else:
                os.remove(export_file)
        options: dict | None = self.server.options.get('plugins')
        if options:
            options['Tacview'] |= {'tacviewModuleEnabled': False}
            self.server.options['plugins'] = options
        self.log.info(f"  => {self.name} {version} uninstalled from instance {self.server.instance.name}.")
        return True

    async def update(self, version: str | None = None) -> bool:
        if await super().update(version):
            await self.bot.audit(
                message=_("Tacview updated to version {version} on instance {instance}.").format(
                    version=version, instance=self.server.instance.name
                )
            )
            return True
        else:
            return False

    @override
    def get_ports(self) -> dict[str, Port]:
        ports = {}
        if self.locals.get('tacviewRealTimeTelemetryEnabled', True):
            ports['tacviewRealTimeTelemetryPort'] = Port(
                self.locals.get('tacviewRealTimeTelemetryPort', 42674),
                PortType.TCP,
                public=True
            )
        if self.locals.get('tacviewRemoteControlEnabled', False):
            ports['tacviewRemoteControlPort'] = Port(
                self.locals.get('tacviewRemoteControlPort', 42675),
                PortType.TCP,
                public=True
            )
        return ports

    @override
    async def change_config(self, config: dict):
        if config.get('target') and not self.config.get('target'):
            asyncio.create_task(self.check_log())
        await super().change_config(config)

    @override
    def rename_server(self, old_name: str, new_name: str):
        for port, server_name in type(self)._rtt_ports.items():
            if server_name == old_name:
                type(self)._rtt_ports[port] = new_name
                break
        for port, server_name in type(self)._rcp_ports.items():
            if server_name == old_name:
                type(self)._rcp_ports[port] = new_name
                break
