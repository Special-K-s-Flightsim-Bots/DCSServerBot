import aiohttp
import asyncio
import certifi
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import sys
import zipfile

from contextlib import suppress
from core import InstallableExtension, MizFile, utils, DEFAULT_TAG, Server, UnsupportedMizFileException, \
    ServerMaintenanceManager
from core.extension import version_from_tag
from io import BytesIO
from packaging.version import parse
from typing_extensions import override

# TOML
if sys.version_info >= (3, 11):
    import tomllib as tomli
else:
    import tomli
import tomli_w

__all__ = [
    "RealWeather",
    "RealWeatherException"
]

RW_GITHUB_URL = "https://api.github.com/repos/evogelsa/dcs-real-weather/releases/latest"
RW_DOWNLOAD_URL = "https://github.com/evogelsa/dcs-real-weather/releases/download/{version}/realweather_{version}.zip"
ANSI_ESCAPE_RE = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')


class RealWeatherException(Exception):
    pass


class RealWeather(InstallableExtension):
    _lock = asyncio.Lock()

    NODE_CONFIG_DICT = {
        "installation": {
            "type": str,
            "label": "Installation Path",
            "placeholder": "Path to DCS Real Weather installation",
            "required": True
        }
    }

    def __init__(self, server: Server, config: dict):
        super().__init__(server, config)
        self.metar = None

    @override
    @property
    def version(self) -> str | None:
        version = utils.get_windows_version(self.get_exe_path())
        if version:
            elements = version.split('.')
            if len(elements) > 3:
                elements = elements[0:3]
            version = '.'.join(elements)
        return version

    @override
    def load_config(self) -> dict:
        try:
            if not self.is_installed():
                return {}
            with open(self.config_path, mode='rb') as infile:
                return tomli.load(infile)
        except Exception as ex:
            raise RealWeatherException( f"Error while reading {self.config_path}: {ex}")

    @override
    def get_config(self, filename: str) -> dict:
        if 'terrains' in self.config:
            miz = MizFile(filename)
            return self.config['terrains'].get(miz.theatre, self.config['terrains'].get(DEFAULT_TAG, {}))
        else:
            return self.config

    def get_inst_path(self) -> str:
        return os.path.expandvars(self.config['installation'])

    def get_exe_path(self):
        return os.path.join(self.get_inst_path(), 'realweather.exe')

    @property
    def config_path(self) -> str:
        return os.path.join(self.get_inst_path(), 'config.toml')

    @staticmethod
    def get_icao_code(filename: str) -> str | None:
        index = filename.find('ICAO_')
        if index != -1:
            return filename[index + 5:index + 9]
        else:
            return None

    async def generate_config(self, input_mission: str, output_mission: str, override: dict | None = None) -> bool:
        tmpfd, tmpname = tempfile.mkstemp()
        os.close(tmpfd)
        try:
            with open(self.config_path, mode='rb') as infile:
                cfg = tomli.load(infile)
        except tomli.TOMLDecodeError as ex:
            raise RealWeatherException(f"Error while reading {self.config_path}: {ex}")

        config = await asyncio.to_thread(self.get_config, input_mission)
        # create proper configuration
        for name, element in cfg.items():
            if name == 'realweather':
                element |= config.get('realweather', {"mission": {}})
                element['mission'] |= config.get('realweather', {}).get('mission', {}) | {
                    "input": input_mission,
                    "output": output_mission
                }
            elif name in config:
                if isinstance(config[name], dict):
                    element |= config[name]
                else:
                    cfg[name] = config[name]
        icao = self.get_icao_code(input_mission)
        if icao and icao != self.config.get('options', {}).get('weather', {}).get('icao'):
            if 'options' not in cfg:
                cfg['options'] = {}
            if 'weather' not in cfg['options']:
                cfg['options']['weather'] = {"enable": True}
            cfg['options']['weather']['icao'] = icao
        # make sure we only have icao or icao-list
        if cfg.get('options', {}).get('weather', {}).get('icao'):
            cfg['options']['weather'].pop('icao-list', None)
        elif cfg.get('options', {}).get('weather', {}).get('icao-list'):
            cfg['options']['weather']['icao'] = ""
        else:
            self.log.debug(f"{self.name}: no ICAO provided, skipping ...")
            return False
        self.locals = utils.deep_merge(cfg, override or {})
        return True

    async def write_config(self):
        cwd = await self.server.get_missions_dir()
        with open(os.path.join(cwd, 'config.toml'), mode='wb') as outfile:
            tomli_w.dump(self.locals, outfile)

    async def run_realweather(self, filename: str, tmpname: str) -> tuple[str, bool]:
        try:
            cwd = await self.server.get_missions_dir()

            def get_logfile():
                return os.path.join(cwd, self.locals.get('realweather', {}).get('log', {}).get('file', 'realweather.log'))

            def cleanup(clean_logfile: bool = True):
                # delete the mission_unpacked directory which might still be there from former RW runs
                mission_unpacked_dir = os.path.join(cwd, 'mission_unpacked')
                if os.path.exists(mission_unpacked_dir):
                    utils.safe_rmtree(mission_unpacked_dir)
                # move the logfile to old
                if clean_logfile:
                    path = get_logfile()
                    old_file = path + '.old'
                    if os.path.exists(old_file):
                        os.remove(old_file)
                    if os.path.exists(path):
                        os.rename(path, old_file)

            def run_subprocess():
                # double-check that no mission_unpacked dir is there
                cleanup(clean_logfile=True)
                # run RW
                self.log.debug(f"{self.name}: Running Real Weather: {self.get_exe_path()} in {cwd}")
                process = subprocess.Popen(
                    [self.get_exe_path()],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd
                )
                stdout, stderr = process.communicate()
                if process.returncode != 0:
                    text = stdout.decode('utf-8', errors='replace') if isinstance(stdout,
                                                                                  (bytes, bytearray)) else stdout
                    error = ANSI_ESCAPE_RE.sub('', text or '')
                    message = f"Error during {self.name}: {process.returncode} - {error}"
                    if self.config.get('ignore_errors', False):
                        self.log.error(message)
                    else:
                        raise RealWeatherException(message)
                    return

                text = stdout.decode('utf-8', errors='replace') if isinstance(stdout,
                                                                              (bytes, bytearray)) else stdout
                output = ANSI_ESCAPE_RE.sub('', text or '')
                metar = next((x for x in output.split('\n') if 'METAR:' in x), "")
                remarks = self.locals.get('realweather', {}).get('mission', {}).get('brief', {}).get('remarks', '')
                matches = re.search(rf"(?<=METAR: )(.*)(?= {remarks})", metar)
                if matches:
                    self.metar = matches.group(0)
                if self.config.get('debug', False):
                    self.log.debug(output)

            async with type(self)._lock:
                try:
                    # write config.toml under the lock: servers that share a missions directory share this file,
                    # and another server writing its own config before this run would make it process the wrong
                    # mission (and leave this one's output empty)
                    await self.write_config()
                    await asyncio.to_thread(run_subprocess)
                finally:
                    cleanup(clean_logfile=False)

            # check if DCS Real Weather corrupted the miz file
            await asyncio.to_thread(MizFile, tmpname)

            # mission is good, take it
            new_filename = utils.create_writable_mission(filename)
            shutil.copy2(tmpname, new_filename)
            return new_filename, True
        except UnsupportedMizFileException:
            raise RealWeatherException(f"{self.name}: Could not process mission due to an internal error.")
        except Exception as ex:
            self.log.exception(ex)
            raise
        finally:
            os.remove(tmpname)

    @override
    async def modify_mission(self, filename: str, *,
                             preset: dict | list | str | None = None) -> tuple[str, bool]:
        tmpfd, tmpname = tempfile.mkstemp()
        os.close(tmpfd)
        self.metar = None
        if await self.generate_config(filename, tmpname):
            return await self.run_realweather(filename, tmpname)
        else:
            return filename, False

    async def apply_realweather(self, filename: str, config: dict, use_orig: bool = True) -> str:
        tmpfd, tmpname = tempfile.mkstemp()
        os.close(tmpfd)
        if use_orig:
            filename = utils.get_orig_file(filename)
        self.metar = None
        if await self.generate_config(filename, tmpname, config):
            return (await self.run_realweather(filename, tmpname))[0]
        else:
            return filename

    @override
    async def render(self, param: dict | None = None) -> dict:
        ret = await super().render(param)
        icao = self.config.get('options', {}).get('weather', {}).get('icao')
        if self.metar:
            value = f'METAR: {self.metar}'
        elif icao:
            value = f'ICAO: {icao}'
        else:
            value = 'enabled'
        return ret | {
            "value": value
        }

    @override
    async def render_public(self, param: dict | None = None) -> dict:
        return await self.render(param)

    def is_available(self) -> bool:
        installation = self.config.get('installation')
        if not installation:
            self.log.error(f"  => {self.name}: No 'installation' specified in your nodes.yaml.")
            return False
        if not os.path.exists(self.get_exe_path()):
            self.log.error(f"  => {self.name}: {self.get_exe_path()} not found.")
            return False
        if not self.version or parse(self.version) < parse('2.0.0'):
            self.log.error(f"  => {self.name}: Versions < 2.0.0 are not supported, please upgrade.")
            return False
        if not os.path.exists(self.config_path):
            self.log.error(f"  => {self.name}: {self.config_path} not found.")
            return False
        return True

    @override
    async def startup(self, *, quiet: bool = False) -> bool:
        return await super().startup(quiet=True)

    @override
    def shutdown(self, *, quiet: bool = False) -> bool:
        return super().shutdown(quiet=True)

    @override
    async def get_latest_version(self) -> str | None:
        with suppress(aiohttp.ClientError):
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(
                    ssl=ssl.create_default_context(cafile=certifi.where()))) as session:
                async with session.get(
                        RW_GITHUB_URL,
                        proxy=self.node.proxy,
                        proxy_auth=self.node.proxy_auth,
                        raise_for_status=True
                ) as response:
                    data = await response.json()
                    if isinstance(data, list):
                        data = data[0]
                    return version_from_tag(data.get('tag_name', ''))
        return None

    @override
    def is_installed(self) -> bool:
        exe = self.get_exe_path()
        return exe is not None and os.path.exists(exe)

    async def do_install(self, version: str) -> bool:
        try:
            async with ServerMaintenanceManager(self.node, shutdown=False):
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                            RW_DOWNLOAD_URL.format(version='v' + version),
                            raise_for_status=True,
                            proxy=self.node.proxy,
                            proxy_auth=self.node.proxy_auth
                    ) as response:
                        os.makedirs(self.get_inst_path(), exist_ok=True)
                        inst_path = self.get_inst_path()
                        with zipfile.ZipFile(BytesIO(await response.content.read())) as z:
                            for member in z.namelist():
                                destination_path = os.path.join(inst_path, member)
                                with open(destination_path, 'wb') as output_file:
                                    output_file.write(z.read(member))
                        return True
        except Exception as ex:
            self.log.warning(f"Failed to install {self.name}: {ex}")
            return False

    @override
    async def install(self, version: str | None = None) -> bool:
        if self.is_installed():
            return True
        try:
            if not version:
                version = await self.get_latest_version()
            if await self.do_install(version):
                self.log.info(f"{self.name} version {version} installed.")
                return True
            return False
        except Exception as ex:
            self.log.error(f"Failed to install {self.name}: {ex}")
            return False

    @override
    async def uninstall(self) -> bool:
        # we do not uninstall DCS Real Weather itself
        return True

    @override
    async def repair(self) -> bool:
        if self.is_installed():
            utils.safe_rmtree(self.get_inst_path())
            self.log.info(f"{self.name} uninstalled.")
        version = self.version
        return await self.install(version)
