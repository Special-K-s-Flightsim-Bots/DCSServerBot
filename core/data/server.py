from __future__ import annotations
import asyncio
import os
import uuid

from abc import ABC, abstractmethod
from core import utils
from core.const import DEFAULT_TAG
from core.utils.performance import PerformanceLog, performance_log
from core.translations import get_translation
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .dataobject import DataObject
from .const import Status, Coalition, Channel, Side, Port
from ..utils.helper import YAMLError, async_cache

from core.utils.yaml_helper import new_yaml
from ruamel.yaml.error import MarkedYAMLError

if TYPE_CHECKING:
    from core import Extension, Instance, Mission, UploadStatus, Player
    from services.servicebus import ServiceBus

__all__ = ["Server"]

# Internationalisation
_ = get_translation('core')

#: The ``Side`` a coalition chat addresses, for the FAN-OUT of :meth:`Server.sendChatMessage`.
#: ``Coalition.ALL`` is deliberately absent: it is the game's own server-wide broadcast and takes no
#: side. Every other member addresses the players of the side named here.
_COALITION_SIDES: dict[Coalition, Side] = {
    Coalition.NEUTRAL: Side.NEUTRAL,
    Coalition.RED: Side.RED,
    Coalition.BLUE: Side.BLUE,
}


@dataclass
class Server(DataObject, ABC):
    port: Port
    bus: ServiceBus = field(compare=False)
    _instance: Instance | None = field(compare=False, default=None)
    _channels: dict[Channel, int] = field(default_factory=dict, compare=False)
    _status: Status = field(default=Status.UNREGISTERED, compare=False)
    status_change: asyncio.Event = field(compare=False, init=False)
    _options: utils.SettingsDict | utils.RemoteSettingsDict | None = field(default=None, compare=False)
    _settings: utils.SettingsDict | utils.RemoteSettingsDict | None = field(default=None, compare=False)
    current_mission: Mission | None = field(default=None, compare=False)
    _mission_id: int | None = field(default=None, compare=False)
    players: dict[str, Player] = field(default_factory=dict, compare=False)
    num_players: int | None = field(default=None, compare=False)
    players_by_id: dict[int, Player] = field(default_factory=dict, compare=False)
    _maintenance: bool = field(compare=False, default=False)
    restart_pending: bool = field(default=False, compare=False)
    on_mission_end: dict = field(default_factory=dict, compare=False)
    on_coalition_win: dict = field(default_factory=dict, compare=False)
    on_empty: dict = field(default_factory=dict, compare=False)
    extensions: dict[str, Extension] = field(default_factory=dict, compare=False)
    afk: dict[str, datetime] = field(default_factory=dict, compare=False)
    listeners: dict[str, asyncio.Future] = field(default_factory=dict, compare=False)
    locals: dict = field(default_factory=dict, compare=False)
    last_seen: datetime = field(compare=False, default=datetime.now(timezone.utc))
    restart_time: datetime | None = field(compare=False, default=None)
    idle_since: datetime | None = field(compare=False, default=None)
    resources: dict = field(repr=False, default_factory=dict)

    def __post_init__(self):
        super().__post_init__()
        self.status_change = asyncio.Event()
        self.locals = self.read_locals()

    @abstractmethod
    async def reload(self):
        raise NotImplementedError()

    def read_locals(self) -> dict:
        config_file = os.path.join(self.node.config_dir, 'servers.yaml')
        if os.path.exists(config_file):
            try:
                validation = self.node.config.get('validation', 'lazy')
                if validation in ['strict', 'lazy']:
                    utils.validate(config_file, ['schemas/servers_schema.yaml'],
                                   raise_exception=(validation == 'strict'))

                data = new_yaml().load(Path(config_file).read_text(encoding='utf-8'))
            except MarkedYAMLError as ex:
                raise YAMLError(config_file, ex)
            _locals = utils.deep_merge(data.get(DEFAULT_TAG, {}), data.get(self.name, {}))
            _locals['messages'] = {
                "greeting_message_members": "{player.name}, welcome back to {server.name}!",
                "greeting_message_unmatched": "{player.name}, please use /linkme in our Discord, if you want to see your user stats!",
                "message_server_locked": "This server is currently locked and cannot be joined.",
                "message_player_default_username": "Please change your default player name at the top right of the multiplayer selection list to an individual one!",
                "message_player_username": "Please change your name to join our server.",
                "message_player_inappropriate_username": "Your username contains a curseword. It needs to be changed to join this server.",
                "message_ban": "You are banned from this server. Reason: {}",
                "message_reserved": "This server is locked for specific users.\nPlease contact a server admin.",
                "message_no_voice": 'You need to be in voice channel "{}" to use this server!',
                "message_seat_locked": 'Your player is currently locked.'
            } | _locals.get('messages', {})
            return _locals
        return {}

    @property
    def instance(self) -> Instance | None:
        return self._instance

    @instance.setter
    def instance(self, instance: Instance):
        self.set_instance(instance)

    def set_instance(self, instance: Instance):
        self._instance = instance
        self._instance.server = self

    @property
    def status(self) -> Status:
        return self._status

    @status.setter
    def status(self, status: Status | str):
        self.set_status(status)

    def reconcile_status(self, status: Status | str):
        """Apply a status reported by the other side of a handshake, without publishing it back.

        ``Unregistered`` states that the reporting side does not know yet, so it never replaces a
        status this object already holds; a concrete status is applied. The write deliberately
        bypasses ``set_status``: a handshake reconciles this copy, it does not issue an order to
        the reporting node.
        """
        new_status = status if isinstance(status, Status) else Status(status)
        if new_status == Status.UNREGISTERED or new_status == self._status:
            return
        self.last_seen = datetime.now(timezone.utc)
        self._status = new_status
        self.status_change.set()
        self.status_change.clear()

    @property
    def mission_id(self) -> int:
        if not self._mission_id:
            with self.pool.connection() as conn:
                cursor = conn.execute("""
                    SELECT id FROM missions 
                    WHERE server_name = %s AND mission_end IS NULL
                    ORDER BY mission_start DESC
                    LIMIT 1
                """, (self.name, ))
                row = cursor.fetchone()
                if row:
                    self._mission_id = row[0]
        return self._mission_id or -1

    @mission_id.setter
    def mission_id(self, mission_id: int):
        self._mission_id = mission_id

    # allow overloading of setter
    def set_status(self, status: Status | str):
        if isinstance(status, str):
            new_status = Status(status)
        else:
            new_status = status
        if new_status != self._status:
            #self.log.debug(f"{self.name}: {self._status.name} => {new_status.name}")
            self.last_seen = datetime.now(timezone.utc)
            self._status = new_status
            self.status_change.set()
            self.status_change.clear()
            if not isinstance(status, str) and not (self.node.master and not self.is_remote):
                self.bus.loop.create_task(self.bus.send_to_node({
                    "command": "rpc",
                    "object": "Server",
                    "server_name": self.name,
                    "params": {
                        "status": self._status.value
                    }
                }, node=self.node.name))

    @property
    def maintenance(self) -> bool:
        return self._maintenance

    @maintenance.setter
    def maintenance(self, maintenance: bool):
        self.set_maintenance(maintenance)

    def set_maintenance(self, maintenance: str | bool):
        if isinstance(maintenance, str):
            new_maintenance = maintenance.lower() == 'true'
        else:
            new_maintenance = maintenance
        if new_maintenance != self._maintenance:
            self._maintenance = new_maintenance
            if not isinstance(maintenance, str) and not (self.node.master and not self.is_remote):
                self.bus.loop.create_task(self.bus.send_to_node({
                    "command": "rpc",
                    "object": "Server",
                    "params": {
                        "maintenance": str(maintenance)
                    },
                    "server_name": self.name
                }, node=self.node.name))
            else:
                self.update_maintenance()

    def update_maintenance(self):
        with self.pool.connection() as conn:
            conn.execute("UPDATE servers SET maintenance = %s WHERE server_name = %s",
                         (self._maintenance, self.name))

    @property
    def display_name(self) -> str:
        return utils.escape_string(self.name)

    @property
    def coalitions(self) -> bool:
        return self.locals.get('coalitions') is not None

    @property
    def hidden(self) -> bool:
        """Whether this server stays out of every PUBLIC listing (``hidden: true``, default ``false``).

        Management is unaffected: the console, the Discord commands and the server's own embeds read
        the server regardless. Set in the merged ``servers.yaml`` block, so ``DEFAULT`` inherits it.
        """
        return bool(self.locals.get('hidden', False))

    @abstractmethod
    async def get_missions_dir(self) -> str:
        raise NotImplementedError()

    def add_player(self, player: Player):
        """Register *player*: one live record per callsign, one owner per net id."""
        self.evict_name_collision(player)
        self.players[player.ucid] = player
        self.register_player_id(player)

    def remove_player(self, player: Player) -> None:
        """Forget *player* completely: its ucid key and every net id that still points at it."""
        if self.players.get(player.ucid) is player:
            self.players.pop(player.ucid, None)
        for player_id in [pid for pid, other in self.players_by_id.items() if other is player]:
            self.players_by_id.pop(player_id, None)

    def evict_name_collision(self, player: Player) -> None:
        """Drop records that still carry *player*'s callsign under another ucid.

        DCS admits one connected player per name, so any other record with that name belongs to
        a pilot who has already left; left in place it wins :meth:`get_player`'s name lookup and
        a later event is attributed to somebody who is not flying. Records of *player*'s own
        ucid are kept so a reconnect updates the same object.
        """
        for other in list(self.players.values()):
            if other is player or other.ucid == player.ucid or other.name != player.name:
                continue
            self.log.debug(f"Dropping stale player record {other.name} (ucid={other.ucid}, id={other.id}).")
            self.remove_player(other)

    def register_player_id(self, player: Player, previous_id: int | None = None) -> None:
        """Make *player* the owner of its net id, and only of that id.

        A DCS net id is reissued to the next connection, so the key the player held before must
        not survive — but only when it still maps to this player; if another player has claimed
        it since, that mapping is the correct one.
        """
        if (previous_id is not None and previous_id != player.id
                and self.players_by_id.get(previous_id) is player):
            self.players_by_id.pop(previous_id, None)
        self.players_by_id[player.id] = player

    def get_player(self, **kwargs) -> Player | None:
        # Check for IDs
        if 'ucid' in kwargs:
            player = self.players.get(kwargs['ucid'])
            if player and (kwargs.get('active') is None or player.active == kwargs['active']):
                return player
            return None
        elif 'id' in kwargs:
            if kwargs['id'] == -1:
                return None
            player = self.players_by_id.get(kwargs['id'])
            if player and (kwargs.get('active') is None or player.active == kwargs['active']):
                return player
            return None

        for player in self.players.values():
            if player.id == 1:
                continue
            if kwargs.get('active') is not None and player.active != kwargs['active']:
                continue
            if 'discord_id' in kwargs and player.member and player.member.id == kwargs['discord_id']:
                return player
            if 'unit_id' in kwargs and player.unit_id == kwargs['unit_id']:
                return player
            if 'name' in kwargs and player.name == kwargs['name']:
                return player
            if 'ipaddr' in kwargs and player.ipaddr == kwargs['ipaddr']:
                return player
        return None

    def clear_players(self):
        self.players.clear()
        self.players_by_id.clear()

    def get_active_players(self, *, side: Side | None = None) -> list[Player]:
        return [x for x in self.players.values() if x.active and (not side or side == x.side)]

    def get_crew_members(self, pilot: Player | None) -> list[Player]:
        members = []
        if pilot:
            members.append(pilot)
            # now find any crew members
            for player in self.players.values():
                if player.active and player.slot == pilot.slot and player.sub_slot > 0:
                    members.append(player)
        return members

    def is_populated(self) -> bool:
        if self.status in [Status.RUNNING, Status.PAUSED] and self.get_active_players():
            return True
        return False

    def is_public(self) -> bool:
        if self.settings.get('password'):
            return False
        else:
            return True

    async def move_to_spectators(self, player: Player, reason: str = 'n/a'):
        await self.send_to_dcs({
            "command": "force_player_slot",
            "playerID": player.id,
            "sideID": 0,
            "slotID": "",
            "reason": reason
        })

    async def kick(self, player: Player, reason: str = 'n/a'):
        await self.send_to_dcs({
            "command": "kick",
            "id": player.id,
            "reason": reason
        })

    @property
    @abstractmethod
    def settings(self) -> dict:
        raise NotImplementedError()

    @property
    @abstractmethod
    def options(self) -> dict:
        raise NotImplementedError()

    @abstractmethod
    async def get_current_mission_file(self) -> str | None:
        raise NotImplementedError()

    @abstractmethod
    async def get_current_mission_theatre(self) -> str | None:
        raise NotImplementedError()

    @abstractmethod
    async def send_to_dcs(self, message: dict):
        raise NotImplementedError()

    @abstractmethod
    async def rename(self, new_name: str, update_settings: bool = False) -> None:
        raise NotImplementedError()

    @abstractmethod
    async def unlink(self):
        raise NotImplementedError()

    @abstractmethod
    async def startup(self, modify_mission: bool | None = True, use_orig: bool | None = True, *,
                      preset: dict | list | str | None = None,
                      preset_name: str | list[str] | None = None,
                      announce: bool = False) -> None:
        raise NotImplementedError()

    async def send_to_dcs_sync(self, message: dict, timeout: int | None = 10) -> dict | None:
        with PerformanceLog(f"DCS: dcsbot.{message['command']}()"):
            future = self.bus.loop.create_future()
            token = 'sync-' + str(uuid.uuid4())
            message['channel'] = token
            self.listeners[token] = future
            try:
                await self.send_to_dcs(message)
                return await asyncio.wait_for(future, timeout)
            finally:
                self.listeners.pop(token, None)

    async def sendChatMessage(self, coalition: Coalition, message: str, sender: str | None = None):
        """Post a chat line to the whole server, or to the active players of ONE side.

        ``Coalition.ALL`` is the game's own server-wide broadcast (``net.send_chat``): one payload per
        line of *message*, no recipient. DCS has no coalition-scoped chat broadcast, so any other side
        is delivered as a FAN-OUT — one TARGETED line per active player of that side, through
        :meth:`Player.sendChatMessage` (the ``net.send_chat_to`` primitive), and nothing at all where
        that side has nobody flying.

        The players enumerated are THIS object's own. The process that holds a server holds its
        players (an agent-hosted server's players live on the master, whose ``ServerProxy`` this runs
        on) and each targeted line reaches the owning node through :meth:`send_to_dcs`.
        """
        if coalition == Coalition.ALL:
            # ``splitlines()``, not ``split('\n')``: a line typed into the web console arrives with
            # CRLF breaks, and splitting on '\n' alone leaves the '\r' at the end of every line,
            # which DCS prints as a visible character after the text. A blank line carries no
            # message and is dropped.
            for msg in message.splitlines():
                if not msg.strip():
                    continue
                await self.send_to_dcs({
                    "command": "sendChatMessage",
                    "from": sender,
                    "message": msg
                })
            return
        side = _COALITION_SIDES.get(coalition)
        if side is None:
            raise ValueError(f"{coalition!r} is not a coalition a chat line can be addressed to.")
        for player in self.get_active_players(side=side):
            await player.sendChatMessage(message, sender)

    async def sendPopupMessage(self, recipient: Coalition | str, message: str, timeout: int | None = -1,
                               sender: str | None = None):
        if timeout == -1:
            timeout = self.locals.get('message_timeout', 10)
        await self.send_to_dcs({
            "command": "sendPopupMessage",
            "to": 'coalition' if isinstance(recipient, Coalition) else 'group',
            "id": recipient.value if isinstance(recipient, Coalition) else recipient,
            "from": sender,
            "message": message,
            "time": timeout
        })

    async def playSound(self, recipient: Coalition | str, sound: str):
        await self.send_to_dcs({
            "command": "playSound",
            "to": 'coalition' if isinstance(recipient, Coalition) else 'group',
            "id": recipient.value if isinstance(recipient, Coalition) else recipient,
            "sound": sound
        })

    async def setMarker(self, recipient: Coalition | str, lat: str, lon: str, text: str, readonly: bool = False,
                        message: str | None = None) -> int:
        ret = await self.send_to_dcs_sync({
            "command": "setMarker",
            "to": 'coalition' if isinstance(recipient, Coalition) else 'group',
            "id": recipient.value if isinstance(recipient, Coalition) else recipient,
            "lat": lat,
            "lon": lon,
            "text": text,
            "readonly": readonly,
            "message": message
        })
        return ret['id']

    async def removeMarker(self, marker_id: int):
        await self.send_to_dcs_sync({
            "command": "removeMarker",
            "id": marker_id
        })

    async def lock(self, message: str | None = None):
        await self.send_to_dcs({
            "command": "lock_server",
            "message": message
        })

    async def unlock(self):
        await self.send_to_dcs({
            "command": "unlock_server"
        })

    @abstractmethod
    async def stop(self) -> None:
        raise NotImplementedError()

    @performance_log()
    async def start(self, *, preset: dict | list | str | None = None) -> bool:
        """Start the server process.

        ``preset`` is the weather a LAUNCH already applied before this start — the scheduler's
        stop-then-start shape. It is recorded by the OWNING NODE (``ServerImpl.start``): this base
        carries the value and writes nothing, and the remote path (``ServerProxy.start``) hands a stated
        preset to the node, whose ``start`` writes the record.
        """
        if self.status == Status.STOPPED:
            timeout = 300 if self.node.locals.get('slow_system', False) else 180
            self.status = Status.LOADING
            rc = await self.send_to_dcs_sync({"command": "start_server"}, timeout)
            if rc['result'] == 0:
                await self.wait_for_status_change([Status.PAUSED, Status.RUNNING], timeout)
                return True
        return False

    @abstractmethod
    async def restart(self, modify_mission: bool | None = True, use_orig: bool | None = True, *,
                      preset: dict | list | str | None = None,
                      preset_name: str | list[str] | None = None,
                      announce: bool = False) -> None:
        raise NotImplementedError()

    @abstractmethod
    async def getStartIndex(self) -> int:
        raise NotImplementedError()

    @abstractmethod
    async def setStartIndex(self, mission_id: int) -> None:
        raise NotImplementedError()

    @abstractmethod
    async def setPassword(self, password: str | None):
        raise NotImplementedError()

    @abstractmethod
    async def setCoalitionPassword(self, coalition: Coalition, password: str):
        raise NotImplementedError()

    @abstractmethod
    async def addMission(self, path: str, *, idx: int = -1, autostart: bool = False) -> list[str]:
        raise NotImplementedError()

    @abstractmethod
    async def deleteMission(self, mission_id: int) -> list[str]:
        raise NotImplementedError()

    @abstractmethod
    async def replaceMission(self, mission_id: int, path: str) -> list[str]:
        raise NotImplementedError()

    @abstractmethod
    async def loadMission(self, mission: int | str, modify_mission: bool | None = True,
                          use_orig: bool | None = True, no_reload: bool | None = False, *,
                          preset: dict | list | str | None = None,
                          preset_name: str | list[str] | None = None,
                          announce: bool = False) -> bool | None:
        raise NotImplementedError()

    @abstractmethod
    async def loadNextMission(self, modify_mission: bool | None = True, use_orig: bool | None = True) -> bool:
        raise NotImplementedError()

    @abstractmethod
    async def getMissionList(self) -> list[str]:
        raise NotImplementedError()

    @abstractmethod
    async def setMissionList(self, missions: list[str]) -> list[str]:
        raise NotImplementedError()

    @abstractmethod
    async def getAllMissionFiles(self) -> list[tuple[str, str]]:
        raise NotImplementedError()

    @abstractmethod
    async def modifyMission(self, filename: str, preset: list | dict, use_orig: bool = True) -> str:
        raise NotImplementedError()

    @abstractmethod
    async def uploadMission(
            self, filename: str, url: str, *, missions_dir: str | None = None, force: bool = False
    ) -> UploadStatus:
        raise NotImplementedError()

    @abstractmethod
    async def apply_mission_changes(self, filename: str | None = None, use_orig: bool | None = True, *,
                                    preset: dict | list | str | None = None,
                                    preset_name: str | list[str] | None = None,
                                    announce: bool = False) -> str | None:
        raise NotImplementedError()

    @property
    def channels(self) -> dict[Channel, int]:
        if not self._channels:
            if 'channels' not in self.locals and self.name != 'n/a':
                self.log.warning(f"No channels defined in servers.yaml for server {self.name}!")
            self._channels = {}
            for key, value in self.locals.get('channels', {}).items():
                self._channels[Channel(key)] = int(value)
            self._channels.setdefault(Channel.STATUS, -1)
            self._channels.setdefault(Channel.CHAT, -1)
            self._channels.setdefault(Channel.EVENTS, self._channels[Channel.CHAT])
            self._channels.setdefault(Channel.VOICE, -1)
            self._channels.setdefault(Channel.AUDIT, -1)

            if Channel.COALITION_BLUE_CHAT in self._channels:
                self._channels.setdefault(Channel.COALITION_BLUE_EVENTS,
                                          self._channels[Channel.COALITION_BLUE_CHAT])

            if Channel.COALITION_RED_CHAT in self._channels:
                self._channels.setdefault(Channel.COALITION_RED_EVENTS,
                                          self._channels[Channel.COALITION_RED_CHAT])
        return self._channels

    @abstractmethod
    async def update_channels(self, channels: dict[str, int]) -> None:
        raise NotImplementedError()

    async def wait_for_status_change(self, status: list[Status], timeout: int = 60) -> None:
        async def wait(s: list[Status]):
            while self.status not in s:
                await self.status_change.wait()

        if self.status not in status:
            await asyncio.wait_for(wait(status), timeout)

    @abstractmethod
    async def shutdown(self, force: bool = False) -> None:
        raise NotImplementedError()

    @abstractmethod
    async def init_extensions(self) -> list[str]:
        raise NotImplementedError()

    @abstractmethod
    async def prepare_extensions(self):
        raise NotImplementedError()

    @abstractmethod
    async def persist_settings(self):
        raise NotImplementedError()

    @abstractmethod
    async def render_extensions(self, *, public: bool = False) -> list[dict]:
        raise NotImplementedError()

    @abstractmethod
    async def is_running(self) -> bool:
        raise NotImplementedError()

    @abstractmethod
    async def run_on_extension(self, extension: str, method: str, **kwargs) -> Any:
        raise NotImplementedError()

    @abstractmethod
    async def config_extension(self, name: str, config: dict | None = None) -> dict:
        raise NotImplementedError()

    @abstractmethod
    async def enable_extension(self, name: str, config: dict | None = None) -> bool:
        raise NotImplementedError()

    @abstractmethod
    async def disable_extension(self, name: str) -> bool:
        raise NotImplementedError()

    @abstractmethod
    async def cleanup(self) -> None:
        raise NotImplementedError()

    @abstractmethod
    async def install_plugin(self, plugin: str) -> None:
        raise NotImplementedError()

    @abstractmethod
    async def uninstall_plugin(self, plugin: str) -> None:
        raise NotImplementedError()

    @async_cache
    async def list_extensions(self, *, only_installable: bool = False, active: bool | None = None) -> list[str]:
        raise NotImplementedError()

    @abstractmethod
    async def get_config(self) -> dict:
        raise NotImplementedError()
