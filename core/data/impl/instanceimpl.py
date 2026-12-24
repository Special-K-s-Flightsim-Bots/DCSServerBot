from __future__ import annotations

import os
import psycopg

from core import Instance, InstanceBusyError, Status, utils, DataObjectFactory
from core.autoexec import Autoexec
from core.const import SAVED_GAMES
from core.utils.helper import SettingsDict, is_stated_server_name, stated_server_name
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing_extensions import override

if TYPE_CHECKING:
    from core import Server

__all__ = ["InstanceImpl"]


@dataclass
@DataObjectFactory.register()
class InstanceImpl(Instance):

    @override
    def __post_init__(self):
        super().__post_init__()
        self.is_remote = False
        self.missions_dir = os.path.expandvars(self.locals.get('missions_dir', os.path.join(self.home, 'Missions')))
        os.makedirs(self.missions_dir, exist_ok=True)
        os.makedirs(os.path.join(self.missions_dir, 'Scripts'), exist_ok=True)
        # check / fix autoexec.cfg
        autoexec = Autoexec(instance=self)
        # check WebGUI port
        webgui_port = self.locals.get('webgui_port')
        if webgui_port and webgui_port != autoexec.webgui_port:
            autoexec.webgui_port = webgui_port
        else:
            self.locals['webgui_port'] = autoexec.webgui_port or 8088

        dcs_config = self.node.locals.get('DCS', {})
        # check UPnP
        net = {}
        if autoexec.net:
            net |= autoexec.net
        dirty = False
        use_upnp = dcs_config.get('use_upnp', self.node.locals.get('use_upnp', True))
        if use_upnp != net.get('use_upnp', True):
            net['use_upnp'] = use_upnp
            dirty |= True
        # removed as of DCS 2.9.19
#        # set new security settings (as of DCS 2.9.18)
#        allow_unsafe_api = dcs_config.get('allow_unsafe_api', ["userhooks"])
#        allow_dostring_in = dcs_config.get('allow_dostring_in', ["server", "mission"])
#        if set(allow_unsafe_api) != set(net.get('allow_unsafe_api', set())):
#            net['allow_unsafe_api'] = allow_unsafe_api
#            dirty |= True
#        if set(allow_dostring_in) != net.get('allow_dostring_in', set()):
#            net['allow_dostring_in'] = allow_dostring_in
#            dirty |= True
        if dirty:
            autoexec.net = net
        self._server_name = None
        settings_path = os.path.join(self.home, 'Config', 'serverSettings.lua')
        if os.path.exists(settings_path):
            settings = SettingsDict(self, settings_path, root='cfg')
            self._server_name = self._resolve_server_name(settings, settings_path)
            dcs_port = self.locals.get('dcs_port')
            if dcs_port:
                settings['port'] = dcs_port
            else:
                self.locals['dcs_port'] = settings.get('port', 10308)
        self.update_instance()

    def _stored_server_name(self) -> str | None:
        """The server name ``instances`` stores for this ``(node, instance)``, or ``None``."""
        with self.pool.connection() as conn:
            cursor = conn.execute(
                "SELECT server_name FROM instances WHERE node = %s AND instance = %s",
                (self.node.name, self.name))
            row = cursor.fetchone()
        if not row or not row[0]:
            return None
        name = str(row[0]).strip()
        return name if is_stated_server_name(name) else None

    def _resolve_server_name(self, settings: SettingsDict, settings_path: str) -> str | None:
        """The server name this instance carries, from the file when stated and the DB otherwise."""
        stated = stated_server_name(settings, clean_parse=not settings.used_fallback_parser)
        if stated:
            return stated
        stored = self._stored_server_name()
        if stored:
            if settings.used_fallback_parser or settings.get('name') != stored:
                self.log.warning(f"Instance {self.name}: serverSettings.lua states no usable name, "
                                 f"restoring \"{stored}\" from the database.")
                settings['name'] = stored
            else:
                self.log.warning(f"Instance {self.name}: serverSettings.lua states no usable name, "
                                 f"keeping \"{stored}\" from the database.")
            return stored
        self.log.warning(f"Instance {self.name}: {os.path.basename(settings_path)} states no usable "
                         f"server name and the database has none stored.")
        return None

    @property
    def server_name(self) -> str:
        if self.server:
            return self.server.name
        else:
            return self._server_name

    def update_instance(self):
        try:
            with self.pool.connection() as conn:
                conn.execute("""
                    INSERT INTO instances (node, instance, port)
                    VALUES (%s, %s, %s) 
                    ON CONFLICT (node, instance) DO UPDATE 
                    SET port=excluded.port 
                """, (self.node.name, self.name, self.locals.get('bot_port', 6666)))
        except psycopg.errors.UniqueViolation:
            self.log.error(f"bot_port {self.locals.get('bot_port', 6666)} is already in use on node {self.node.name}!")
            raise

    @override
    @property
    def home(self) -> str:
        return os.path.expandvars(self.locals.get('home', os.path.join(SAVED_GAMES, self.name)))

    def update_server(self, server: Server | None = None):
        name = server.name if server and server.name != 'n/a' else None
        with self.pool.connection() as conn:
            if name is not None and not is_stated_server_name(name):
                # never overwrite the stored identity with an unstated/default name
                conn.execute("""
                    UPDATE instances SET last_seen = (now() AT TIME ZONE 'utc') 
                    WHERE node = %s AND instance = %s
                """, (self.node.name, self.name))
                return
            conn.execute("""
                UPDATE instances SET server_name = %s, last_seen = (now() AT TIME ZONE 'utc') 
                WHERE node = %s AND instance = %s
            """, (name, self.node.name, self.name))

    @override
    def set_server(self, server: Server | None):
        if self._server and self._server.status not in [Status.UNREGISTERED, Status.SHUTDOWN]:
            raise InstanceBusyError()
        self._server = server
        # delete the serverSettings.lua to unlink the current server
        if not server:
            settings_path = os.path.join(self.home, 'Config', 'serverSettings.lua')
            if os.path.exists(settings_path):
                os.remove(settings_path)
        self._prepare()
        if server and server.name:
            server.instance = self
        self.update_server(server)

    def _prepare(self):
        if 'DCS' not in self.node.locals:
            return
        # desanitisation of Slmod (if there)
        if self.node.locals['DCS'].get('desanitize', True):
            # check for SLmod and desanitize its MissionScripting.lua
            for version in range(5, 7):
                filename = os.path.join(self.home, 'Scripts', 'net', f'Slmodv7_{version}',
                                        'SlmodMissionScripting.lua')
                if os.path.exists(filename):
                    utils.desanitize(self, filename)
                    break
