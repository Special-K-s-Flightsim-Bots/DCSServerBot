from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, cast

import discord

from core import EventListener, Server, Status, UploadStatus, event
from core.services.registry import ServiceRegistry
from services.bot import BotService

from . import discord_buttons, writes
from .allowlist import (
    batch_runtime_clsids, default_cache_root, general_fingerprint, load_aircraft_stations,
    merge_non_weapon_clsids, merge_runtime_weapons, resolve_allowlist, resolve_general_allowlist,
    resolve_ws_types, store_aircraft_stations, unresolved_clsids,
)
from .detectors import (
    AllowedWeaponsWatch, DetectorSet, Finding, Frame, ShotLedger, SpawnWatch, WeaponOwnerWatch,
    WeaponWatch, detector_settings, owner_byte, parse_weapon_exemptions,
)

if TYPE_CHECKING:
    from .commands import Anticheat

AMMO_RESYNC_GRACE_S = 3.0
DEFAULT_ALERT_COOLDOWN_S = 300.0
# Seconds a CLSID resolution round waits for every sent acResolveClsids batch to answer.
CLSID_ROUND_TIMEOUT_S = 10.0
# Seconds a station round waits for every acAircraftStations chunk to arrive.
STATION_ROUND_TIMEOUT_S = 10.0
TAKEOFF_SCREENSHOT_TIMEOUT = 10
SCREENSHOT_DELIVERY_MODES = ('evidence', 'alert', 'both')
SCREENSHOT_MODES = ('none',) + SCREENSHOT_DELIVERY_MODES
LEGACY_SCREENSHOTS_WARNING = (
    "screenshots.on_takeoff / screenshots.deliver are no longer read; "
    "use screenshots.takeoff (none|evidence|alert|both)")
LEGACY_WEAPON_EXEMPTIONS_WARNING = (
    "allowed_weapons.exemptions is a flat list and is ignored; exempt per aircraft typeName "
    "instead, e.g. exemptions: {Su-27: [weapons.missiles.PL_12], Su-33: [weapons.missiles.PL_12]}")
CANDIDATE_TEXT_LIMIT = 1400
IMAGE_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.webp')
DEFAULT_RETENTION_DAYS = 30
RETENTION_INTERVAL_S = 86400.0


def retention_days(config: dict | None) -> int:
    """Configured retention in days; 0 keeps files and rows forever, invalid keeps the default."""
    raw = (config or {}).get('retention_days', DEFAULT_RETENTION_DAYS)
    if isinstance(raw, bool):
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS
    return days if days >= 0 else DEFAULT_RETENTION_DAYS


def screenshot_attachment_name(key: str) -> str:
    """Attachment filename for a screenshot key, always carrying an image extension."""
    name = os.path.basename(key.replace('\\', '/')).strip()
    if name in ('', '.', '..'):
        name = 'screenshot'
    if not name.lower().endswith(IMAGE_EXTENSIONS):
        name = f'{name}.png'
    return name


def node_dcs_path(node) -> str | None:
    """The DCS installation directory the node configures, expanded; None when absent."""
    node_locals = getattr(node, 'locals', None)
    if not isinstance(node_locals, dict):
        return None
    dcs = node_locals.get('DCS')
    installation = dcs.get('installation') if isinstance(dcs, dict) else None
    return os.path.expandvars(str(installation)) if installation else None


def birth_object_id(initiator: dict) -> int | None:
    """The object internal id of an event initiator: initiator.unit.id_, object_id, id_."""
    unit = initiator.get('unit')
    values = (unit.get('id_') if isinstance(unit, dict) else None,
              initiator.get('object_id'), initiator.get('id_'))
    for value in values:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def event_player_name(initiator: dict) -> str:
    """Player named by an event initiator: name, player, then the initiator unit's player."""
    if not isinstance(initiator, dict):
        return ''
    for key in ('name', 'player'):
        value = initiator.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    unit = initiator.get('unit')
    if isinstance(unit, dict):
        value = unit.get('player')
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def active_players(server) -> list:
    """Active players of a server, or an empty list when the server double has none."""
    getter = getattr(server, 'get_active_players', None)
    if getter is None:
        return []
    try:
        return list(getter())
    except TypeError:
        return []


def unit_player(players: list, initiator: dict, player_name: str):
    """The active player in the event's unit: by player name, then by the unit's object id."""
    if player_name:
        for player in players:
            if getattr(player, 'name', None) == player_name:
                return player
    unit_id = birth_object_id(initiator)
    if unit_id is not None:
        for player in players:
            if getattr(player, 'unit_id', None) == unit_id:
                return player
    return None


def owner_player(players: list, weapon_id):
    """The active player whose DCS net id equals the weapon's owner byte, or None."""
    owner = owner_byte(weapon_id)
    if owner is None:
        return None
    for player in players:
        player_id = getattr(player, 'id', None)
        if isinstance(player_id, int) and not isinstance(player_id, bool) and player_id == owner:
            return player
    return None


@dataclass
class MissionExemptions:
    """Detection exemptions the mission itself configures, from the sampler's acExemptions payload."""
    immortal: bool = False
    unlimited_fuel: bool = False
    unlimited_weapons: bool = False
    immortal_units: set[str] = field(default_factory=set)

    def exempts_detector(self, detector: str) -> bool:
        if detector in ('fuel', 'fuel_flatline'):
            return self.unlimited_fuel
        if detector == 'unlimited_weapons':
            return self.unlimited_weapons
        if detector == 'immortal':
            return self.immortal
        return False

    def exempts_unit(self, name: str) -> bool:
        return name in self.immortal_units


EXEMPTION_NOTICES = (
    ('unlimited_fuel', 'mission unlimited fuel exempts the fuel and fuel_flatline detectors'),
    ('unlimited_weapons', 'mission unlimited weapons exempts the unlimited_weapons detector'),
    ('immortal', 'mission immortal exempts the immortal detector'),
)


def parse_exemptions(data: dict) -> MissionExemptions:
    """Mission exemptions from an acExemptions payload; malformed entries are dropped."""
    if not isinstance(data, dict):
        return MissionExemptions()
    units: set[str] = set()
    raw_units = data.get('immortal_units')
    if isinstance(raw_units, (list, tuple)):
        for name in raw_units:
            if isinstance(name, str) and name.strip():
                units.add(name.strip())
    return MissionExemptions(
        immortal=data.get('immortal') is True,
        unlimited_fuel=data.get('unlimited_fuel') is True,
        unlimited_weapons=data.get('unlimited_weapons') is True,
        immortal_units=units,
    )


DCS_WEAPONS_FILENAME = 'dcs_weapons.json'
DCS_WEAPONS_PATH = default_cache_root() / DCS_WEAPONS_FILENAME


def dcs_string_list(value) -> list[str]:
    """Strings from a Lua list payload; non-scalar entries are dropped."""
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value
            if isinstance(item, (str, int, float)) and not isinstance(item, bool)]


def dcs_weapon_map(value) -> dict[str, str]:
    """The wsType -> wsTypeStr map from an acDcsWeapons payload; malformed entries dropped."""
    if not isinstance(value, dict):
        return {}
    return {str(key): item.strip() for key, item in value.items()
            if isinstance(key, (str, int)) and not isinstance(key, bool)
            and isinstance(item, str) and item.strip()}


def dcs_int(value) -> int:
    """Non-boolean integer payload field; anything else is 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def write_dcs_weapons(payload: dict, path: Path | None = None) -> Path:
    """Write the DCS warehouse weapons dump to the anticheat cache atomically."""
    target = Path(path) if path is not None else DCS_WEAPONS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write('\n')
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


@dataclass
class ClsidResolutionRound:
    """One acResolveClsids round: every sent batch, its answers and the merged result."""
    round_id: str
    batches: dict[str, list[str]] = field(default_factory=dict)   # batch id -> requested clsids
    pending: set[str] = field(default_factory=set)                # batch ids still answered-none
    mapping: dict[str, str] = field(default_factory=dict)         # clsid -> typeName
    no_ws_type: set[str] = field(default_factory=set)             # clsids without a wsType
    timer: asyncio.Task | None = None


@dataclass
class StationRound:
    """One acReadStations round: the chunk count, received chunks and reassembled aircraft."""
    round_id: str
    chunk_count: int | None = None
    chunks: dict[int, dict] = field(default_factory=dict)   # chunk index -> aircraft map
    total_aircraft: int = 0
    timer: asyncio.Task | None = None


@dataclass
class SpawnAlert:
    """A burst finding whose alert has not reached the admins yet."""
    finding: Finding
    mission_time: float
    candidates: list[tuple[str, str, str]]


@dataclass
class WeaponAlert:
    """A weapon-owner incident whose alert has not reached the admins yet."""
    finding: Finding
    mission_time: float
    shooter: str
    shooter_ucid: str | None


@dataclass
class ServerState:
    detectors: DetectorSet
    ledger: ShotLedger
    spawn: SpawnWatch
    weapons: WeaponWatch
    weapon_owner: WeaponOwnerWatch
    allowed_weapons: AllowedWeaponsWatch | None = None
    mission: str | None = None
    sessions: dict[str, int] = field(default_factory=dict)     # ucid -> session id
    samples: dict[str, int] = field(default_factory=dict)     # ucid -> frames seen
    ucids: dict[str, str] = field(default_factory=dict)       # player name -> ucid
    ammo: dict[str, dict] = field(default_factory=dict)       # player name -> uid/in_air/counts
    types: dict[str, str] = field(default_factory=dict)       # player name -> aircraft type
    limits: dict[str, dict] = field(default_factory=dict)     # aircraft type -> DCS descriptor limits
    life0: dict[str, float] = field(default_factory=dict)     # aircraft type -> initial hit points
    sampling_sent: bool = False                               # startSampling requested this state
    ammo_resync_until: float = 0.0                            # monotonic deadline for pre-resync ammo
    alerted: dict[tuple[str, str], float] = field(default_factory=dict)
    spawn_alert: SpawnAlert | None = None
    weapon_alert: WeaponAlert | None = None
    captured: set[str] = field(default_factory=set)           # ucids captured this session
    unresponsive: set[str] = field(default_factory=set)       # ucids whose capture timed out
    capture_tasks: dict[object, asyncio.Task] = field(default_factory=dict)  # ucid or capture key
    capture_serial: int = 0
    no_screenshot_logged: bool = False
    missing_player_logged: set[tuple[str, str]] = field(default_factory=set)  # (ucid, detector)
    screenshot_legacy_logged: bool = False
    screenshot_invalid_logged: bool = False
    screenshot_channel_invalid_logged: bool = False
    exemptions_legacy_logged: bool = False
    exemptions: MissionExemptions = field(default_factory=MissionExemptions)
    exemption_logged: set[str] = field(default_factory=set)
    allowed_weapons_warned: set[str] = field(default_factory=set)
    allowed_weapons_task: asyncio.Task | None = None
    allowed_weapons_generation: int = 0

    def cancel_allowed_weapons(self) -> None:
        """Cancel the background matrix resolve and invalidate any in-flight token."""
        self.allowed_weapons_generation += 1
        task = self.allowed_weapons_task
        self.allowed_weapons_task = None
        if task is not None and not task.done():
            task.cancel()

    def cancel_captures(self) -> None:
        for task in list(self.capture_tasks.values()):
            if not task.done():
                task.cancel()
        self.capture_tasks.clear()

    def cancel_player_captures(self, ucid: str) -> None:
        """Cancel every pending capture of one player, takeoff and per-detector alike."""
        keys = [key for key in self.capture_tasks
                if key == ucid or (isinstance(key, tuple) and key[0] == ucid)]
        for key in keys:
            task = self.capture_tasks.pop(key)
            if not task.done():
                task.cancel()


class AnticheatEventListener(EventListener["Anticheat"]):

    def __init__(self, plugin: "Anticheat"):
        super().__init__(plugin)
        self.states: dict[str, ServerState] = {}
        self.general_startup_task: asyncio.Task | None = None
        self.general_startup_key: str | None = None
        self.retention_task: asyncio.Task | None = None
        self.clsid_rounds: dict[str, ClsidResolutionRound] = {}
        self.clsid_round_counter = 0

    async def shutdown(self) -> None:
        task = getattr(self, 'retention_task', None)
        self.retention_task = None
        if task is not None and not task.done():
            task.cancel()

    # -- retention cleanup -----------------------------------------------------------------
    def start_retention_cleanup(self) -> asyncio.Task | None:
        """Start the daily retention pass once per listener; returns the running task."""
        current = getattr(self, 'retention_task', None)
        if current is not None and not current.done():
            return current
        task = asyncio.create_task(self._retention_loop())
        self.retention_task = task
        return task

    async def _retention_loop(self) -> None:
        try:
            while True:
                await self.run_retention_cleanup()
                await asyncio.sleep(RETENTION_INTERVAL_S)
        except asyncio.CancelledError:
            raise

    async def run_retention_cleanup(self, now: datetime | None = None) -> dict[str, int]:
        """Delete expired screenshots, clips, files and closed sessions for every server."""
        moment = now or datetime.now(timezone.utc).replace(tzinfo=None)
        servers = getattr(self.bot, 'servers', None) or {}
        totals = {"screenshots": 0, "clips": 0, "sessions": 0}
        for server in servers.values():
            try:
                days = retention_days(self.get_config(server))
                if days <= 0:
                    continue
                cutoff = moment - timedelta(days=days)
                removed = await writes.purge_retention(self.apool, server.name, cutoff)
                await self._remove_retention_files(server, 'screenshots', removed.get('screenshots'))
                await self._remove_retention_files(server, 'clips', removed.get('clips'))
                counts = {key: len(removed.get(key) or ()) if key != 'sessions'
                          else int(removed.get(key) or 0)
                          for key in totals}
                for key, count in counts.items():
                    totals[key] += count
                protected_raw = removed.get("protected") or {}
                protected = {key: int(protected_raw.get(key) or 0) for key in totals}
                if any(counts.values()) or any(protected.values()):
                    self.log.info(
                        "Anticheat retention on %s: removed %d screenshots, %d clips and "
                        "%d closed sessions older than %d days; kept %d screenshots, %d clips "
                        "and %d sessions of confirmed findings",
                        server.name, counts["screenshots"], counts["clips"],
                        counts["sessions"], days,
                        protected["screenshots"], protected["clips"], protected["sessions"])
            except Exception as ex:  # noqa: BLE001 - one server must not stop the pass
                self.log.warning("Anticheat retention on %s failed: %s", server.name, ex)
        return totals

    async def _remove_retention_files(self, server: Server, kind: str, paths) -> None:
        node = getattr(server, 'node', None)
        remover = getattr(node, 'remove_file', None)
        if remover is None:
            return
        for path in paths or ():
            if not path or writes.is_archived_evidence_path(path):
                continue
            try:
                await remover(path)
            except Exception as ex:  # noqa: BLE001 - a missing file is already gone
                self.log.debug("Anticheat retention: %s file %s on %s was not removed: %s",
                               kind, path, server.name, ex)

    # -- startup general map ---------------------------------------------------------------
    def start_general_allowlist(self) -> asyncio.Task | None:
        """Start the one background general-map resolve for the node's DCS installation."""
        self.start_retention_cleanup()
        if self.general_startup_task is not None and not self.general_startup_task.done():
            return self.general_startup_task
        node = self.plugin.node
        dcs_path = node_dcs_path(node)
        if not dcs_path:
            self.log.warning(
                "Anticheat: node config has no DCS.installation path; "
                "general allowed-weapons map not built at startup")
            return None
        self.general_startup_key = dcs_path
        task = asyncio.create_task(self._resolve_general_startup(dcs_path))
        self.general_startup_task = task
        return task

    async def _resolve_general_startup(self, dcs_path: str) -> None:
        """Resolve the node general map off the event loop; never raises."""
        label = getattr(self.plugin.node, 'name', None) or 'node'
        try:
            await asyncio.to_thread(
                resolve_general_allowlist, dcs_path,
                label=label, log=self.log)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - startup resolution never breaks the plugin
            self.log.warning(
                "Anticheat: general allowed-weapons startup resolution failed for %s (%s): %s",
                label, dcs_path, exc)

    async def _await_general_startup(self, server: Server) -> None:
        """Wait for a still-running startup resolve of the same installation before refreshing."""
        task = getattr(self, 'general_startup_task', None)
        if task is None or task.done():
            return
        if getattr(self, 'general_startup_key', None) != self._dcs_path(server):
            return
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                return
            raise
        except Exception:  # noqa: BLE001 - a failed startup resolve is retried by the refresh
            pass

    # -- state -----------------------------------------------------------------------------
    def _state(self, server: Server) -> ServerState:
        state = self.states.get(server.name)
        if state is None:
            detectors = self.get_config(server).get('detectors') or {}
            state = self.states[server.name] = ServerState(
                detectors=DetectorSet(detectors),
                ledger=ShotLedger(detectors),
                spawn=SpawnWatch(detectors),
                weapons=WeaponWatch(detectors),
                weapon_owner=WeaponOwnerWatch(detectors),
            )
            state.allowed_weapons = self._allowed_weapons(server, detectors, state)
            self._warn_legacy_weapon_exemptions(server, state, detectors)
        return state

    def _warn_legacy_weapon_exemptions(self, server: Server, state: ServerState,
                                       detectors: dict) -> None:
        """Log one warning per server when the retired flat exemptions list is configured."""
        if state.exemptions_legacy_logged:
            return
        block = detector_settings(detectors, 'allowed_weapons')
        _exemptions, legacy = parse_weapon_exemptions(block.get('exemptions'))
        if not legacy:
            return
        state.exemptions_legacy_logged = True
        self.log.warning("Anticheat: %s: %s", server.name, LEGACY_WEAPON_EXEMPTIONS_WARNING)

    @staticmethod
    def _dcs_path(server: Server) -> str | None:
        """The DCS installation directory the node configures, expanded; None when absent."""
        return node_dcs_path(getattr(server, 'node', None))

    @staticmethod
    def _instance_home(server: Server) -> str | None:
        """The instance's Saved Games home, expanded; None when absent."""
        instance = getattr(server, 'instance', None)
        home = getattr(instance, 'home', None) if instance else None
        return os.path.expandvars(str(home)) if home else None

    @staticmethod
    def _instance_name(server: Server) -> str | None:
        """The instance name of one server; None when absent."""
        instance = getattr(server, 'instance', None)
        name = getattr(instance, 'name', None) if instance else None
        return str(name) if name else None

    def _allowed_weapons(self, server: Server, detectors: dict,
                         state: ServerState) -> AllowedWeaponsWatch:
        block = detector_settings(detectors, 'allowed_weapons')
        configured = block.get('data_file') or None
        path = configured if isinstance(configured, str) and configured else None
        try:
            allowlist = resolve_allowlist(
                self._dcs_path(server), self._instance_home(server),
                instance_name=self._instance_name(server), data_file=path,
                generate=False, label=server.name, log=self.log,
                warned=state.allowed_weapons_warned)
        except (OSError, ValueError) as exc:
            self.log.warning("Anticheat: allowed_weapons data could not be loaded: %s", exc)
            allowlist = {}
        return AllowedWeaponsWatch(detectors, allowlist)

    def _schedule_allowed_weapons_refresh(self, server: Server, state: ServerState) -> None:
        """Resolve the matrix in the background; a new schedule supersedes the running one.

        The detector is suspended from here until the refresh swaps the resolved matrix in,
        so no finding is raised against a matrix that is already known to be superseded.
        """
        state.cancel_allowed_weapons()
        state.allowed_weapons_generation += 1
        token = state.allowed_weapons_generation
        if state.allowed_weapons is not None:
            state.allowed_weapons.suspend()
        task = asyncio.create_task(self._refresh_allowed_weapons(server, state, token))
        state.allowed_weapons_task = task

        def _done(finished: asyncio.Task, current: ServerState = state) -> None:
            if current.allowed_weapons_task is finished:
                current.allowed_weapons_task = None

        task.add_done_callback(_done)

    def _warn_refresh_failure(self, server: Server, state: ServerState, exc: Exception) -> None:
        """Log a background refresh failure once per server; later failures stay at DEBUG."""
        key = 'refresh_failed'
        if key in state.allowed_weapons_warned:
            self.log.debug("Anticheat: allowed-weapons refresh failed on %s: %s",
                           server.name, exc)
            return
        state.allowed_weapons_warned.add(key)
        self.log.warning("Anticheat: allowed-weapons refresh failed on %s: %s",
                         server.name, exc)

    async def _refresh_allowed_weapons(self, server: Server, state: ServerState,
                                       token: int | None = None) -> None:
        """Resolve the instance matrix off the event loop: cache hit, regenerate or fallback."""
        detectors = self.get_config(server).get('detectors') or {}
        self._warn_legacy_weapon_exemptions(server, state, detectors)
        block = detector_settings(detectors, 'allowed_weapons')
        configured = block.get('data_file') or None
        data_file = configured if isinstance(configured, str) and configured else None

        def superseded() -> bool:
            return token is not None and state.allowed_weapons_generation != token

        await self._await_general_startup(server)
        try:
            allowlist = await asyncio.to_thread(
                resolve_allowlist, self._dcs_path(server), self._instance_home(server),
                instance_name=self._instance_name(server), data_file=data_file,
                label=server.name, log=self.log,
                warned=state.allowed_weapons_warned, cancelled=superseded)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a refresh failure never breaks the listener
            self._warn_refresh_failure(server, state, exc)
            if state.allowed_weapons is not None:
                if not data_file and await self._request_station_dump(server):
                    state.allowed_weapons.suspend()
                else:
                    state.allowed_weapons.resume()
            return
        if superseded():
            return
        if state.allowed_weapons is None:
            state.allowed_weapons = AllowedWeaponsWatch(detectors, allowlist)
        else:
            state.allowed_weapons.set_allowlist(allowlist)
        # Hold checks until the runtime station table is resolved: the matrix just swapped in
        # lacks the unit-database weapons while no station map is cached for this fingerprint.
        state.allowed_weapons.suspend()
        if not data_file and await self._request_station_dump(server):
            state.allowed_weapons.suspend()
        else:
            state.allowed_weapons.resume()
        await self._request_clsid_resolution(server)

    def _rounds(self) -> dict[str, ClsidResolutionRound]:
        """The per-server CLSID resolution rounds, created lazily for partially built instances."""
        rounds = getattr(self, 'clsid_rounds', None)
        if rounds is None:
            rounds = self.clsid_rounds = {}
        return rounds

    def _station_rounds(self) -> dict[str, StationRound]:
        """The per-server station rounds, created lazily for partially built instances."""
        rounds = getattr(self, 'station_rounds', None)
        if rounds is None:
            rounds = self.station_rounds = {}
        return rounds

    @staticmethod
    def _cancel_station_timer(round_state: StationRound) -> None:
        task = round_state.timer
        round_state.timer = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _request_station_dump(self, server: Server) -> bool:
        """Ask DCS for the unit-database station table when none is cached for this install.

        Returns True while the runtime station table for the server is unresolved after this
        call (a station round is pending).
        """
        dcs_path = self._dcs_path(server)
        if not dcs_path:
            return False
        if self._station_rounds().get(server.name) is not None:
            return True
        try:
            fingerprint = await asyncio.to_thread(general_fingerprint, dcs_path)
            station_map = await asyncio.to_thread(load_aircraft_stations, fingerprint)
        except Exception as exc:  # noqa: BLE001 - a failed lookup never breaks the listener
            self.log.debug("Anticheat: station cache lookup failed on %s: %s",
                           server.name, exc)
            return False
        if station_map:
            return False
        counter = getattr(self, 'station_round_counter', 0) + 1
        self.station_round_counter = counter
        current = StationRound(round_id=str(counter))
        self._station_rounds()[server.name] = current
        try:
            await server.send_to_dcs({'command': 'acReadStations',
                                      'round_id': current.round_id})
        except Exception as exc:  # noqa: BLE001 - a failed send never breaks the listener
            self._station_rounds().pop(server.name, None)
            self.log.debug("Anticheat: station request failed on %s: %s", server.name, exc)
            return False
        current.timer = asyncio.get_running_loop().create_task(
            self._expire_station_round(server, current.round_id))
        return True

    def _sync_allowed_weapons_suspension(self, server: Server, state: ServerState) -> None:
        """Suspend the detector while a refresh or station round is pending, else resume it."""
        watch = getattr(state, 'allowed_weapons', None)
        if watch is None:
            return
        task = getattr(state, 'allowed_weapons_task', None)
        pending = (task is not None and not task.done()) \
            or self._station_rounds().get(server.name) is not None
        if pending:
            watch.suspend()
        else:
            watch.resume()

    def _resume_after_station_round(self, server: Server) -> None:
        """Re-enable the detector when a station round ended and no refresh is pending."""
        state = getattr(self, 'states', {}).get(server.name)
        if state is not None:
            self._sync_allowed_weapons_suspension(server, state)

    async def _expire_station_round(self, server: Server, round_id: str) -> None:
        """Drop a station round whose chunks did not all arrive before the timeout."""
        try:
            await asyncio.sleep(STATION_ROUND_TIMEOUT_S)
        except asyncio.CancelledError:
            return
        current = self._station_rounds().get(server.name)
        if current is None or current.round_id != round_id:
            return
        current.timer = None
        self._station_rounds().pop(server.name, None)
        self.log.warning(
            "Anticheat runtime stations on %s: timed out with %d of %s chunk(s) received",
            server.name, len(current.chunks), current.chunk_count)
        self._resume_after_station_round(server)

    @staticmethod
    def _cancel_round_timer(round_state: ClsidResolutionRound) -> None:
        task = round_state.timer
        round_state.timer = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _request_clsid_resolution(self, server: Server) -> None:
        """Ask DCS for the wsType of every unresolved CLSID in one timed round of batches."""
        dcs_path = self._dcs_path(server)
        if not dcs_path:
            return
        try:
            clsids = await asyncio.to_thread(
                unresolved_clsids, dcs_path, self._instance_name(server))
        except Exception as exc:  # noqa: BLE001 - a failed request never breaks the listener
            self.log.debug("Anticheat: unresolved CLSID lookup failed on %s: %s",
                           server.name, exc)
            return
        batches = batch_runtime_clsids(clsids)
        if not batches:
            return
        rounds = self._rounds()
        previous = rounds.pop(server.name, None)
        if previous is not None:
            self._cancel_round_timer(previous)
        counter = getattr(self, 'clsid_round_counter', 0) + 1
        self.clsid_round_counter = counter
        current = ClsidResolutionRound(round_id=str(counter))
        for index, batch in enumerate(batches):
            batch_id = f'{counter}:{index}'
            current.batches[batch_id] = list(batch)
            current.pending.add(batch_id)
        for batch_id, batch in current.batches.items():
            try:
                await server.send_to_dcs({'command': 'acResolveClsids', 'clsids': batch,
                                          'batch_id': batch_id})
            except Exception as exc:  # noqa: BLE001 - a failed send never breaks the listener
                self.log.debug("Anticheat: CLSID resolution request failed on %s: %s",
                               server.name, exc)
                current.pending.discard(batch_id)
        if not current.pending:
            return
        rounds[server.name] = current
        current.timer = asyncio.get_running_loop().create_task(
            self._expire_clsid_round(server, current.round_id))

    async def _expire_clsid_round(self, server: Server, round_id: str) -> None:
        """Merge a round once its timeout passes without every batch answering."""
        try:
            await asyncio.sleep(CLSID_ROUND_TIMEOUT_S)
        except asyncio.CancelledError:
            return
        current = self._rounds().get(server.name)
        if current is None or current.round_id != round_id:
            return
        current.timer = None
        self.log.warning(
            "Anticheat runtime CLSIDs on %s: %d of %d batch(es) timed out; "
            "merging the %d answered CLSID(s)",
            server.name, len(current.pending), len(current.batches),
            len(current.mapping))
        await self._finish_clsid_round(server, current)

    async def _finish_clsid_round(self, server: Server,
                                  current: ClsidResolutionRound) -> None:
        """Merge one finished round into the runtime map and schedule one regeneration."""
        rounds = self._rounds()
        if rounds.get(server.name) is current:
            rounds.pop(server.name, None)
        self._cancel_round_timer(current)
        dcs_path = self._dcs_path(server)
        if not dcs_path:
            self.log.warning("Anticheat runtime CLSIDs on %s: no DCS installation path; "
                             "nothing stored", server.name)
            return
        try:
            fingerprint = general_fingerprint(dcs_path)
            added = merge_runtime_weapons(fingerprint, current.mapping) \
                if current.mapping else 0
            known_added = merge_non_weapon_clsids(fingerprint, current.no_ws_type) \
                if current.no_ws_type else 0
        except (OSError, ValueError) as exc:
            self.log.warning("Anticheat runtime CLSIDs on %s: could not store the map: %s",
                             server.name, exc)
            return
        if current.mapping:
            self.log.info(
                "Anticheat runtime CLSIDs on %s: %d CLSIDs mapped to a typeName, %d new "
                "(fingerprint %s)",
                server.name, len(current.mapping), added, fingerprint[:16])
        if current.no_ws_type:
            self.log.info(
                "Anticheat runtime CLSIDs on %s: %d CLSID(s) reported without a wsType, "
                "%d new non-weapon(s) (fingerprint %s)",
                server.name, len(current.no_ws_type), known_added, fingerprint[:16])
        if not current.mapping:
            requested_total = sum(len(batch) for batch in current.batches.values())
            self.log.info(
                "Anticheat runtime CLSIDs on %s: 0 of %d CLSID(s) mapped to a wsType",
                server.name, requested_total)
        if added or known_added:
            state = self.states.get(server.name)
            if state is not None and self._enabled(server):
                self._schedule_allowed_weapons_refresh(server, state)

    def _enabled(self, server: Server) -> bool:
        return bool(self.get_config(server).get('enabled', True))

    def _alerts(self, server: Server) -> tuple[bool, float, bool]:
        alerts = self.get_config(server).get('alerts') or {}
        return (bool(alerts.get('enabled', True)),
                float(alerts.get('cooldown_s', DEFAULT_ALERT_COOLDOWN_S)),
                bool(alerts.get('mention', True)))

    def _alert_channel(self, server: Server) -> int | None:
        """Configured alert channel id, or None when absent or not a positive channel id."""
        raw = self.get_config(server).get('channel')
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            self.log.debug("Anticheat: ignoring invalid alert channel %r on %s", raw, server.name)
            return None
        return raw

    def _screenshot_channel(self, server: Server) -> int | None:
        """Takeoff screenshot alert channel id, falling back to the alert channel."""
        raw = (self.get_config(server).get('screenshots') or {}).get('channel')
        if raw is None:
            return self._alert_channel(server)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            state = self._state(server)
            if not state.screenshot_channel_invalid_logged:
                state.screenshot_channel_invalid_logged = True
                self.log.warning(
                    "Anticheat: ignoring invalid screenshots.channel value %r on %s",
                    raw, server.name)
            return self._alert_channel(server)
        return raw

    def _detector_alert(self, server: Server, detector: str) -> bool:
        detectors = self.get_config(server).get('detectors') or {}
        return bool(detector_settings(detectors, detector).get('alert', True))

    def _screenshots(self, server: Server) -> str:
        """The takeoff screenshot mode; missing -> evidence, invalid -> none with a warning."""
        block = self.get_config(server).get('screenshots') or {}
        state = self._state(server)
        if 'takeoff' not in block:
            if ('on_takeoff' in block or 'deliver' in block) \
                    and not state.screenshot_legacy_logged:
                state.screenshot_legacy_logged = True
                self.log.warning("Anticheat: %s: %s", server.name, LEGACY_SCREENSHOTS_WARNING)
            return 'evidence'
        mode = block.get('takeoff')
        if not isinstance(mode, str) or mode not in SCREENSHOT_MODES:
            if not state.screenshot_invalid_logged:
                state.screenshot_invalid_logged = True
                self.log.warning(
                    "Anticheat: invalid screenshots.takeoff value %r on %s; treating it as none",
                    mode, server.name)
            return 'none'
        return mode

    def _detector_screenshot(self, server: Server, detector: str) -> str:
        """The screenshot mode of one detector, or ``none`` when absent or invalid."""
        detectors = self.get_config(server).get('detectors') or {}
        mode = detector_settings(detectors, detector).get('screenshot', 'none')
        return mode if mode in SCREENSHOT_DELIVERY_MODES else 'none'

    def _probe(self, server: Server) -> tuple[bool, bool]:
        block = self.get_config(server).get('probe') or {}
        return bool(block.get('ammo', False)), bool(block.get('shots', False))

    def _detector_exempt(self, server: Server, state: ServerState, detector: str) -> bool:
        """True when the mission config exempts *detector* for this mission."""
        return state.exemptions.exempts_detector(detector)

    def _immortal_exempt(self, server: Server, state: ServerState, name: str) -> bool:
        """True when the mission marks this unit/group immortal or enables mission-wide immortal."""
        return state.exemptions.immortal or state.exemptions.exempts_unit(name)

    @staticmethod
    def _screenshot_url(server: Server, key: str) -> str:
        return f"http://127.0.0.1:{server.instance.webgui_port}{key}"

    @staticmethod
    def _find_active_player(server: Server, name: str):
        """The connected player currently occupying a slot under *name*, or None."""
        try:
            return server.get_player(name=name, active=True)
        except TypeError:
            # server doubles that accept only the name keyword
            player = server.get_player(name=name)
            if player is None or getattr(player, 'active', True) is False:
                return None
            return player

    @classmethod
    def _is_active_player(cls, server: Server, name: str) -> bool:
        """True when *name* belongs to a connected client that is in a slot."""
        return cls._find_active_player(server, name) is not None

    def _mark_unresponsive(self, state: ServerState, context: str, name: str, ucid: str,
                           server: Server) -> None:
        """Mark one connection as unable to answer a screenshot request; log once."""
        if ucid in state.unresponsive:
            return
        state.unresponsive.add(ucid)
        self.log.warning(
            "Anticheat: %s screenshot of %s (%s) on %s timed out; skipping further screenshots "
            "for this connection",
            context, name, ucid, server.name)

    def _ucid(self, server: Server, name: str) -> str | None:
        state = self._state(server)
        if name in state.ucids:
            return state.ucids[name]
        player = server.get_player(name=name)
        if not player:
            return None
        state.ucids[name] = player.ucid
        return player.ucid

    # -- takeoff screenshots ---------------------------------------------------------------
    async def _on_takeoff(self, server: Server, data: dict) -> None:
        state = self._state(server)
        deliver = self._screenshots(server)
        if deliver not in SCREENSHOT_DELIVERY_MODES:
            return
        if not (server.settings.get('advanced') or {}).get('server_can_screenshot'):
            if not state.no_screenshot_logged:
                state.no_screenshot_logged = True
                self.log.debug("takeoff screenshots skipped on %s: server_can_screenshot is off",
                               server.name)
            return
        name = (data.get('initiator') or {}).get('name')
        if not name:
            return
        player = self._find_active_player(server, name)
        if not player:
            return
        ucid = player.ucid
        state.ucids[name] = ucid
        if ucid in state.unresponsive or ucid in state.captured or ucid in state.capture_tasks:
            return
        session_id = await self._session(server, ucid)
        if session_id is None:
            return
        task = asyncio.create_task(self._capture_takeoff(
            server, player, ucid, session_id, self._event_time(data), deliver))
        state.capture_tasks[ucid] = task

        def _done(finished: asyncio.Task, key: str = ucid, current: ServerState = state) -> None:
            if current.capture_tasks.get(key) is finished:
                current.capture_tasks.pop(key, None)

        task.add_done_callback(_done)

    async def _capture_takeoff(self, server: Server, player, ucid: str, session_id: int,
                               mission_time: float | None, deliver: str) -> None:
        """Capture one takeoff screenshot and deliver it; never raise out of the task."""
        state = self._state(server)
        try:
            key = await player.take_screenshot(timeout=TAKEOFF_SCREENSHOT_TIMEOUT)
            if not key:
                self._mark_unresponsive(state, 'takeoff', player.name, ucid, server)
                return
            if state.sessions.get(ucid) != session_id:
                return
            image_data = await self._read_screenshot(server, player, ucid, key)
            if image_data is None:
                return
            stored = True
            if deliver in ('evidence', 'both'):
                stored = await self._store_screenshot(server, player, ucid, session_id,
                                                      mission_time, image_data, kind='takeoff')
            alerted = True
            if deliver in ('alert', 'both'):
                alerted = await self._alert_screenshot(server, player, ucid, session_id, key,
                                                       image_data)
            if not (stored and alerted):
                self.log.warning(
                    "Anticheat: takeoff screenshot of %s (%s) on %s was not delivered "
                    "(stored=%s, alerted=%s); keeping the server-side screenshot",
                    player.name, ucid, server.name, stored, alerted)
                return
            if state.sessions.get(ucid) == session_id:
                state.captured.add(ucid)
            try:
                await player.deleteScreenshot(key)
            except Exception as ex:  # noqa: BLE001 - a kept server file must not fail the task
                self.log.warning("Anticheat: could not delete takeoff screenshot %s: %s", key, ex)
        except asyncio.CancelledError:
            raise
        except Exception as ex:  # noqa: BLE001 - the background task must never leak its error
            self.log.exception(ex)

    async def _read_screenshot(self, server: Server, player, ucid: str,
                               key: str, context: str = 'takeoff') -> bytes | None:
        """Fetch the image through the server's own web GUI, on the server's node."""
        image_url = self._screenshot_url(server, key)
        try:
            data = await server.node.read_file(image_url)
        except Exception as ex:  # noqa: BLE001 - an unreadable capture keeps the server-side file
            self.log.exception(ex)
            data = None
        if not data:
            self.log.warning(
                "Anticheat: %s screenshot of %s (%s) on %s could not be read",
                context, player.name, ucid, server.name)
            return None
        return bytes(data)

    async def _store_screenshot(self, server: Server, player, ucid: str, session_id: int,
                                mission_time: float | None, image_data: bytes,
                                label: str | None = None, kind: str | None = None,
                                evidence_id: int | None = None) -> bool:
        context = label or 'takeoff'
        stamp = f"{mission_time if mission_time is not None else 0:.1f}"
        suffix = f"-{label}" if label else ""
        target = os.path.join(server.instance.home, 'Screenshots', 'anticheat',
                              f"ac-{session_id}-{stamp}{suffix}.png")
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(suffix='.png')
            os.close(fd)
            with open(tmp_path, 'wb') as out:
                out.write(image_data)
            create_directory = getattr(server.node, 'create_directory', None)
            if create_directory is not None:
                await create_directory(os.path.dirname(target))
            status = await server.node.write_file(target, tmp_path, overwrite=True)
        except Exception:  # noqa: BLE001 - a failed store keeps the server-side file
            self.log.exception("Anticheat: %s screenshot of %s (%s) on %s was not stored",
                               context, player.name, ucid, server.name)
            status = None
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        if status != UploadStatus.OK:
            self.log.warning(
                "Anticheat: %s screenshot of %s (%s) on %s was not stored (%s)",
                context, player.name, ucid, server.name, status)
            return False
        try:
            await writes.insert_screenshot(self.apool, session_id, ucid, target, mission_time,
                                           kind=kind, evidence_id=evidence_id)
        except Exception:  # noqa: BLE001 - a failed row keeps the server-side file
            self.log.exception(
                "Anticheat: %s screenshot row for %s (%s) on %s was not written",
                context, player.name, ucid, server.name)
            return False
        return True

    async def _alert_screenshot(self, server: Server, player, ucid: str, session_id: int,
                                key: str, image_data: bytes) -> bool:
        _enabled, _cooldown_s, mention = self._alerts(server)
        bot = cast(BotService, ServiceRegistry.get(BotService))
        try:
            delivered = await bot.alert(
                title="Anti-cheat: takeoff screenshot",
                message=(f"Player {player.name} ({ucid}) on {server.name} took off.\n"
                         f"Logged for review — nothing was sanctioned."),
                server=server,
                mention=mention,
                attachment=discord.File(BytesIO(image_data),
                                        filename=screenshot_attachment_name(key)),
                channel=self._screenshot_channel(server),
            )
        except Exception:  # noqa: BLE001 - the capture stays until it is delivered
            self.log.exception("Anticheat: takeoff screenshot alert for %s (%s) failed",
                               player.name, ucid)
            return False
        return bool(delivered)

    # -- detector screenshots --------------------------------------------------------------
    async def _maybe_capture_detector(self, server: Server, ucid: str, name: str,
                                      finding: Finding, mission_time: float | None,
                                      session_id: int, flag_id: int | None = None,
                                      evidence_id: int | None = None) -> None:
        """Capture one screenshot for this finding when the detector configures it."""
        state = self._state(server)
        if finding.detector == 'injected_spawn':
            return
        deliver = self._detector_screenshot(server, finding.detector)
        if deliver not in SCREENSHOT_DELIVERY_MODES:
            return
        log_key = (ucid, finding.detector)
        if ucid in state.unresponsive:
            return
        if not (server.settings.get('advanced') or {}).get('server_can_screenshot'):
            if not state.no_screenshot_logged:
                state.no_screenshot_logged = True
                self.log.debug("%s screenshots skipped on %s: server_can_screenshot is off",
                               finding.detector, server.name)
            return
        player = self._find_active_player(server, name)
        if not player:
            if log_key not in state.missing_player_logged:
                state.missing_player_logged.add(log_key)
                self.log.warning(
                    "Anticheat: %s screenshot of %s (%s) on %s skipped: player not found",
                    finding.detector, name, ucid, server.name)
            return
        state.capture_serial += 1
        key = (ucid, finding.detector, state.capture_serial)
        task = asyncio.create_task(self._capture_detector(
            server, player, ucid, session_id, mission_time, deliver, finding, flag_id,
            evidence_id=evidence_id))
        state.capture_tasks[key] = task

        def _done(finished: asyncio.Task, task_key: tuple = key,
                  current: ServerState = state) -> None:
            if current.capture_tasks.get(task_key) is finished:
                current.capture_tasks.pop(task_key, None)

        task.add_done_callback(_done)

    async def _capture_detector(self, server: Server, player, ucid: str, session_id: int,
                                mission_time: float | None, deliver: str,
                                finding: Finding, flag_id: int | None = None,
                                evidence_id: int | None = None) -> None:
        """Capture one detector finding screenshot and deliver it; never raise out of the task."""
        state = self._state(server)
        label = f"{finding.detector}-{evidence_id}" if evidence_id is not None else finding.detector
        try:
            screenshot_key = await player.take_screenshot(timeout=TAKEOFF_SCREENSHOT_TIMEOUT)
            if not screenshot_key:
                self._mark_unresponsive(state, finding.detector, player.name, ucid, server)
                return
            if state.sessions.get(ucid) != session_id:
                return
            image_data = await self._read_screenshot(server, player, ucid, screenshot_key,
                                                     context=finding.detector)
            if image_data is None:
                return
            stored = True
            if deliver in ('evidence', 'both'):
                stored = await self._store_screenshot(server, player, ucid, session_id,
                                                      mission_time, image_data,
                                                      label=label, kind='detector',
                                                      evidence_id=evidence_id)
            alerted = True
            if deliver in ('alert', 'both'):
                alerted = await self._alert_detector_screenshot(
                    server, player, ucid, screenshot_key, image_data, finding, flag_id)
            if not (stored and alerted):
                self.log.warning(
                    "Anticheat: %s screenshot of %s (%s) on %s was not delivered "
                    "(stored=%s, alerted=%s); keeping the server-side screenshot",
                    finding.detector, player.name, ucid, server.name, stored, alerted)
                return
            try:
                await player.deleteScreenshot(screenshot_key)
            except Exception as ex:  # noqa: BLE001 - a kept server file must not fail the task
                self.log.warning("Anticheat: could not delete %s screenshot %s: %s",
                                 finding.detector, screenshot_key, ex)
        except asyncio.CancelledError:
            raise
        except Exception as ex:  # noqa: BLE001 - the background task must never leak its error
            self.log.exception(ex)

    async def _alert_detector_screenshot(self, server: Server, player, ucid: str, key: str,
                                         image_data: bytes, finding: Finding,
                                         flag_id: int | None = None) -> bool:
        _enabled, _cooldown_s, mention = self._alerts(server)
        bot = cast(BotService, ServiceRegistry.get(BotService))
        try:
            delivered = await bot.alert(
                title=f"Anti-cheat: {finding.detector} screenshot",
                message=(f"Player {player.name} ({ucid}) on {server.name} — "
                         f"{finding.detector}: {finding.detail}\n"
                         f"Logged for review — nothing was sanctioned."),
                server=server,
                mention=mention,
                attachment=discord.File(BytesIO(image_data),
                                        filename=screenshot_attachment_name(key)),
                channel=self._alert_channel(server),
                view=discord_buttons.finding_actions_view(flag_id, ucid),
            )
        except Exception:  # noqa: BLE001 - the capture stays until it is delivered
            self.log.exception("Anticheat: %s screenshot alert for %s (%s) failed",
                               finding.detector, player.name, ucid)
            return False
        return bool(delivered)

    async def _session(self, server: Server, ucid: str) -> int | None:
        state = self._state(server)
        session_id = state.sessions.get(ucid)
        if session_id is not None:
            return session_id
        session_id = await writes.ensure_session(self.apool, server.name, ucid, state.mission)
        if session_id is not None:
            state.sessions[ucid] = session_id
        return session_id

    # -- reporting -------------------------------------------------------------------------
    async def _report(self, server: Server, name: str, finding: Finding,
                      mission_time: float | None) -> None:
        ucid = self._ucid(server, name)
        if not ucid:
            return
        session_id = await self._session(server, ucid)
        if session_id is None:
            return
        evidence_id = await writes.record_evidence(self.apool, session_id, finding, mission_time)
        severity = 'critical' if finding.severity == 'critical' else 'statistical'
        score = 1.0 if severity == 'critical' else 0.25
        flag_id = await writes.open_flag(self.apool, ucid, session_id, severity, score, finding.detail)
        if severity == 'critical':
            await self._alert(server, ucid, name, finding, flag_id)
        await self._maybe_capture_detector(server, ucid, name, finding, mission_time, session_id,
                                           flag_id, evidence_id=evidence_id)

    async def _alert(self, server: Server, ucid: str, name: str, finding: Finding,
                     flag_id: int | None = None) -> None:
        alerts_enabled, cooldown_s, mention = self._alerts(server)
        if not alerts_enabled or not self._detector_alert(server, finding.detector):
            return
        state = self._state(server)
        key = (ucid, finding.detector)
        now = time.monotonic()
        last = state.alerted.get(key)
        if last is not None and now - last < cooldown_s:
            return
        bot = cast(BotService, ServiceRegistry.get(BotService))
        try:
            sent = await bot.alert(
                title="Anti-cheat: suspicious activity",
                message=f"Player {name} ({ucid}) on {server.name}\n"
                        f"{finding.detector}: {finding.detail}\n"
                        f"Logged for review — nothing was sanctioned.",
                server=server,
                mention=mention,
                channel=self._alert_channel(server),
                view=discord_buttons.finding_actions_view(flag_id, ucid),
            )
        except Exception:  # noqa: BLE001 - the cooldown stays unset so the next finding retries
            self.log.exception("Anticheat: alert for %s (%s) %s failed",
                               name, ucid, finding.detector)
            return
        if not sent:
            self.log.warning("Anticheat: alert for %s (%s) %s was not delivered",
                             name, ucid, finding.detector)
            return
        state.alerted[key] = now

    # -- incidents -------------------------------------------------------------------------
    @staticmethod
    def _event_time(data: dict) -> float | None:
        """Mission time of an event, or ``None`` when the payload carries no usable one."""
        raw = data.get('time')
        try:
            value = float(raw) if raw is not None else 0.0
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    @staticmethod
    def _spectators(server: Server) -> list[tuple[str, str, str]]:
        """Every connected account in no aircraft, as ``(name, ucid, ipaddr)``.

        A spectator leaves no slot-log footprint, so this list is the only handle the logs give.
        It is a list of CANDIDATES: the evidence is that units appeared, never that these
        accounts put them there. The address stays in the incident payload, never in an alert.
        """
        return [(player.name, player.ucid, player.ipaddr or '')
                for player in server.get_active_players() if player.slot == -1]

    @staticmethod
    def _candidate_text(candidates: list[tuple[str, str, str]]) -> str:
        if not candidates:
            return "no connected account was in no aircraft at that moment"
        listed: list[str] = []
        for index, (name, ucid, _ipaddr) in enumerate(candidates):
            listed.append(f"{name} ({ucid})")
            if len(", ".join(listed)) > CANDIDATE_TEXT_LIMIT:
                remaining = len(candidates) - index
                listed[-1] = f"and {remaining} more (list truncated)"
                break
        return ", ".join(listed)

    async def _deliver_spawn_alert(self, server: Server, state: ServerState) -> None:
        """Send the pending spawn alert; a failed send keeps the burst armed for the next birth."""
        alert = state.spawn_alert
        if alert is None:
            return
        alerts_enabled, _cooldown_s, mention = self._alerts(server)
        if not alerts_enabled or not self._detector_alert(server, alert.finding.detector):
            # the incident row is already recorded; consume the burst without pinging admins
            state.spawn.confirm()
            state.spawn_alert = None
            return
        measured = alert.finding.measured
        bot = cast(BotService, ServiceRegistry.get(BotService))
        try:
            await bot.alert(
                title="Anti-cheat: units injected into the mission",
                message=(f"{measured['events']} objects were born on {server.name} within "
                         f"{measured['window_s']:.0f} s of each other with no initiator — "
                         f"they were created outside the mission.\n"
                         f"Mission time: {alert.mission_time:.1f}s\n"
                         f"Connected accounts in no aircraft (candidates only, not proof): "
                         f"{self._candidate_text(alert.candidates)}\n"
                         f"Logged for review — nothing was sanctioned and no player is accused."),
                server=server,
                mention=mention,
                channel=self._alert_channel(server),
            )
        except Exception as ex:  # noqa: BLE001 - an undelivered alert is retried, never dropped
            self.log.exception(ex)
            state.spawn.rearm()
            return
        state.spawn.confirm()
        state.spawn_alert = None

    async def _on_unattributed_birth(self, server: Server, data: dict) -> None:
        """One birth with no initiator: count it and, on a burst, record and report an incident."""
        state = self._state(server)
        if not state.spawn.enabled:
            return
        if state.spawn_alert is not None:
            # the previous burst never reached the admins: retry it before counting more
            await self._deliver_spawn_alert(server, state)
            return
        mission_time = self._event_time(data)
        if mission_time is None:
            self.log.debug("birth with no mission time on %s: not counted", server.name)
            return
        finding = state.spawn.feed(mission_time)
        if finding is None:
            return
        candidates = self._spectators(server)
        payload = {
            "mission_time": mission_time,
            "event": data,
            "candidates": [{"name": name, "ucid": ucid, "ipaddr": ipaddr}
                           for name, ucid, ipaddr in candidates],
        }
        try:
            await writes.record_incident(self.apool, server.name, finding, mission_time, payload)
        except Exception as ex:  # noqa: BLE001 - an unavailable store must not swallow the alert
            self.log.exception(ex)
        state.spawn_alert = SpawnAlert(finding, mission_time, candidates)
        await self._deliver_spawn_alert(server, state)

    async def _deliver_weapon_alert(self, server: Server, state: ServerState) -> None:
        """Send the pending weapon-owner alert; a failed send keeps it armed for the next check."""
        alert = state.weapon_alert
        if alert is None:
            return
        alerts_enabled, _cooldown_s, mention = self._alerts(server)
        if not alerts_enabled or not self._detector_alert(server, alert.finding.detector):
            # the incident row is already recorded; consume the finding without pinging admins
            state.weapon_owner.confirm()
            state.weapon_alert = None
            return
        measured = alert.finding.measured
        bot = cast(BotService, ServiceRegistry.get(BotService))
        try:
            await bot.alert(
                title="Anti-cheat: weapon owner mismatch",
                message=(
                    f"A weapon fired on {server.name} has owner byte "
                    f"{measured['weapon_owner_byte']} (object id {measured['weapon_id']}), "
                    f"but its initiator has owner byte {measured['initiator_owner_byte']} "
                    f"— the weapon does not belong to the firing unit.\n"
                    f"Mission time: {alert.mission_time:.1f}s\n"
                    f"Firing unit: {alert.shooter} (candidate only, not proof)\n"
                    f"Logged for review — nothing was sanctioned and no player is accused."),
                server=server,
                mention=mention,
                channel=self._alert_channel(server),
            )
        except Exception as ex:  # noqa: BLE001 - an undelivered alert is retried, never dropped
            self.log.exception(ex)
            state.weapon_owner.rearm()
            return
        state.weapon_owner.confirm()
        state.weapon_alert = None

    async def _check_weapon_owner(self, server: Server, state: ServerState, data: dict,
                                  initiator_data: dict, initiator: str, weapon: str,
                                  weapon_id) -> None:
        """Check one weapon object id against the owner of the player in the firing unit."""
        watch = state.weapon_owner
        if not watch.enabled:
            return
        initiator_id = birth_object_id(initiator_data)
        if state.weapon_alert is not None:
            # the previous incident never reached the admins: retry it before checking more
            await self._deliver_weapon_alert(server, state)
            return
        mission_time = self._event_time(data)
        if mission_time is None:
            self.log.debug("weapon event with no mission time on %s: owner not checked",
                           server.name)
            return
        players = active_players(server)
        seated = unit_player(players, initiator_data, initiator)
        weapon_owner = owner_player(players, weapon_id)
        seated_id = getattr(seated, 'id', None) if seated is not None else None
        if not (isinstance(seated_id, int) and not isinstance(seated_id, bool)):
            seated_id = None
        seated_name = getattr(seated, 'name', '') if seated is not None else ''
        finding = watch.check(
            mission_time, weapon_id, initiator, initiator_id, weapon,
            unit_player_id=seated_id, unit_player_name=seated_name or '')
        if finding is None:
            return
        attributed = weapon_owner or seated
        if attributed is not None:
            # the event belongs to the resolved player: a finding on that player, not an incident
            name = getattr(attributed, 'name', None) or ''
            if name:
                finding.measured['attributed_player'] = name
                await self._report(server, name, finding, mission_time)
            watch.confirm()
            return
        payload = {
            "mission_time": mission_time,
            "event": data,
            "weapon": weapon,
            "weapon_id": finding.measured["weapon_id"],
            "weapon_owner_byte": finding.measured["weapon_owner_byte"],
            "initiator_object_id": finding.measured["initiator_object_id"],
            "initiator_owner_byte": finding.measured["initiator_owner_byte"],
            "shooter": initiator,
            "shooter_ucid": self._ucid(server, initiator) if initiator else None,
        }
        try:
            await writes.record_incident(self.apool, server.name, finding, mission_time, payload)
        except Exception as ex:  # noqa: BLE001 - an unavailable store must not swallow the alert
            self.log.exception(ex)
        state.weapon_alert = WeaponAlert(finding, mission_time, initiator,
                                         payload["shooter_ucid"])
        await self._deliver_weapon_alert(server, state)

    def _record_immortal_hit(self, server: Server, state: ServerState, data: dict,
                             shooter: str, target: dict, weapon: str) -> None:
        """Record one S_EVENT_HIT on a tracked player aircraft for the immortal detector."""
        if not state.detectors.enabled("immortal"):
            return
        target_uid = birth_object_id(target)
        if target_uid is None or target_uid <= 0:
            return
        player_name = state.detectors.player_for_uid(target_uid)
        if player_name is None:
            return
        target_name = target.get("unit_name") or target.get("name")
        if self._immortal_exempt(server, state, player_name):
            return
        if isinstance(target_name, str) and target_name \
                and self._immortal_exempt(server, state, target_name):
            return
        mission_time = self._event_time(data)
        if mission_time is None:
            return
        state.detectors.record_hit(mission_time, target_uid, shooter, weapon)

    # -- events ----------------------------------------------------------------------------
    @event(name="onPlayerConnect")
    async def onPlayerConnect(self, server: Server, data: dict) -> None:
        if not self._enabled(server):
            return
        ucid = data.get('ucid')
        if not ucid:
            return
        state = self._state(server)
        state.sessions.pop(ucid, None)
        state.captured.discard(ucid)
        state.unresponsive.discard(ucid)
        state.cancel_player_captures(ucid)
        name = data.get('name')
        if name:
            state.ucids[name] = ucid
            state.detectors.clear_session(name)
            if state.allowed_weapons is not None:
                state.allowed_weapons.clear_session(name)
        state.detectors.reset_player(name)
        session_id = await writes.open_session(self.apool, server.name, ucid, state.mission,
                                               name=name)
        if session_id is not None:
            state.sessions[ucid] = session_id

    @event(name="onPlayerDisconnect")
    async def onPlayerDisconnect(self, server: Server, data: dict) -> None:
        if not self._enabled(server):
            return
        ucid = data.get('ucid')
        if not ucid:
            player = server.get_player(id=data.get('id'), active=True)
            if not player:
                player = server.get_player(id=data.get('id'))
            ucid = player.ucid if player else None
        if not ucid:
            return
        state = self._state(server)
        name = data.get('name')
        if not name:
            player = server.get_player(id=data.get('id'), active=True)
            if not player:
                player = server.get_player(id=data.get('id'))
            name = getattr(player, 'name', None) if player else None
        if name:
            state.detectors.reset_player(name)
            state.detectors.clear_session(name)
            if state.allowed_weapons is not None:
                state.allowed_weapons.clear_session(name)
        session_id = state.sessions.pop(ucid, None)
        state.captured.discard(ucid)
        state.unresponsive.discard(ucid)
        state.cancel_player_captures(ucid)
        if session_id is not None:
            await writes.close_session(self.apool, session_id)

    @event(name="onPlayerStop")
    async def onPlayerStop(self, server: Server, data: dict) -> None:
        """Drop the player's track when the slot empties; the next flight starts fresh."""
        if not self._enabled(server):
            return
        state = self.states.get(server.name)
        name = data.get('name')
        if not name and data.get('ucid'):
            player = server.get_player(ucid=data.get('ucid'))
            name = getattr(player, 'name', None) if player else None
        if state is not None and name:
            state.detectors.reset_player(name)

    @event(name="onPlayerChangeSlot")
    async def onPlayerChangeSlot(self, server: Server, data: dict) -> None:
        """Drop the player's track on a slot change: the next aircraft starts fresh."""
        if not self._enabled(server):
            return
        state = self.states.get(server.name)
        name = data.get('name')
        if not name and data.get('ucid'):
            player = server.get_player(ucid=data.get('ucid'))
            name = getattr(player, 'name', None) if player else None
        if state is not None and name:
            state.detectors.reset_player(name)

    @event(name="registerDCSServer")
    async def registerDCSServer(self, server: Server, data: dict) -> None:
        if not self._enabled(server):
            return
        if server.status == Status.RUNNING:
            state = self._state(server)
            self._schedule_allowed_weapons_refresh(server, state)
            await self._start_sampling(server)

    @event(name="onMissionLoadEnd")
    async def onMissionLoadEnd(self, server: Server, data: dict) -> None:
        state = self._state(server)
        state.cancel_allowed_weapons()
        state.cancel_captures()
        state.detectors.reset()
        state.ledger.reset()
        state.spawn.reset()
        state.weapon_owner.reset()
        state.weapons.reset()
        if state.allowed_weapons is not None:
            state.allowed_weapons.reset()
        state.ammo.clear()
        state.types.clear()
        state.limits.clear()
        state.life0.clear()
        state.spawn_alert = None
        state.weapon_alert = None
        state.sessions.clear()
        state.samples.clear()
        state.ucids.clear()
        state.alerted.clear()
        state.captured.clear()
        state.unresponsive.clear()
        state.exemptions = MissionExemptions()
        state.exemption_logged.clear()
        mission = getattr(server, 'current_mission', None)
        state.mission = getattr(mission, 'name', None)
        if self._enabled(server):
            self._schedule_allowed_weapons_refresh(server, state)
            await self._start_sampling(server)

    async def _start_sampling(self, server: Server) -> None:
        state = self._state(server)
        config = self.get_config(server)
        message = {
            'command': 'startSampling',
            'hz': int(config.get('samples_per_second', 5)),
            'flush_s': int(config.get('flush_seconds', 1)),
            'ammo_sample_seconds': float(config.get('ammo_sample_seconds', 2.0)),
        }
        probe_ammo, probe_shots = self._probe(server)
        if probe_ammo:
            message['probe_ammo'] = True
        if probe_shots:
            message['probe_shots'] = True
        await server.send_to_dcs(message)
        state.ammo.clear()
        state.weapons.reset()
        if state.allowed_weapons is not None:
            state.allowed_weapons.reset()
            self._sync_allowed_weapons_suspension(server, state)
        state.sampling_sent = True
        state.ammo_resync_until = time.monotonic() + AMMO_RESYNC_GRACE_S

    @event(name="onSimulationStop")
    async def onSimulationStop(self, server: Server, data: dict) -> None:
        state = self._state(server)
        for ucid, samples in state.samples.items():
            session_id = state.sessions.get(ucid)
            if session_id is not None:
                await writes.update_samples(self.apool, session_id, samples)
        await writes.close_sessions(self.apool, server.name)
        state.cancel_allowed_weapons()
        state.cancel_captures()
        state.detectors.reset()
        state.ledger.reset()
        state.spawn.reset()
        state.weapon_owner.reset()
        state.weapons.reset()
        if state.allowed_weapons is not None:
            state.allowed_weapons.reset()
        state.ammo.clear()
        state.types.clear()
        state.limits.clear()
        state.life0.clear()
        state.spawn_alert = None
        state.weapon_alert = None
        state.sessions.clear()
        state.samples.clear()
        state.ucids.clear()
        state.captured.clear()
        state.unresponsive.clear()
        state.exemptions = MissionExemptions()
        state.exemption_logged.clear()

    @event(name="acExemptions")
    async def acExemptions(self, server: Server, data: dict) -> None:
        if not self._enabled(server):
            return
        state = self._state(server)
        state.exemptions = parse_exemptions(data)
        for option, notice in EXEMPTION_NOTICES:
            if getattr(state.exemptions, option) and option not in state.exemption_logged:
                state.exemption_logged.add(option)
                self.log.info("Anticheat: %s: %s for this mission", server.name, notice)

    @event(name="acDcsWeapons")
    async def acDcsWeapons(self, server: Server, data: dict) -> None:
        if not self._enabled(server):
            return
        weapons = dcs_weapon_map(data.get('weapons'))
        payload = {
            'server': server.name,
            'probe_env': str(data.get('probe_env') or ''),
            'weapon_count': len(weapons),
            'aircraft_count': dcs_int(data.get('aircraft_count')),
            'aircraft_with_type': dcs_int(data.get('aircraft_with_type')),
            'samples': dcs_string_list(data.get('samples')),
            'aircraft_samples': dcs_string_list(data.get('aircraft_samples')),
            'base_index': str(data.get('base_index') or ''),
            'base_keys': dcs_string_list(data.get('base_keys')),
            'clsid_probe': dcs_string_list(data.get('clsid_probe')),
            'weapon_probe': dcs_string_list(data.get('weapon_probe')),
            'weapons': weapons,
        }
        try:
            path = write_dcs_weapons(payload)
        except OSError as exc:
            self.log.warning("Anticheat probe: could not write %s on %s: %s",
                             DCS_WEAPONS_PATH, server.name, exc)
            return
        self.log.info(
            "Anticheat probe DCS weapons on %s: %d weapons, %d aircraft (%d with type), "
            "%d clsid results -> %s",
            server.name, len(weapons), payload['aircraft_count'],
            payload['aircraft_with_type'], len(payload['clsid_probe']), path)

    @event(name="acClsidWeapons")
    async def acClsidWeapons(self, server: Server, data: dict) -> None:
        if not self._enabled(server):
            return
        dcs_path = self._dcs_path(server)
        if not dcs_path:
            self.log.warning("Anticheat runtime CLSIDs on %s: no DCS installation path; "
                             "nothing stored", server.name)
            return
        mapping = resolve_ws_types(dcs_path, data.get('ws_types'))
        batch_id = data.get('batch_id')
        if not isinstance(batch_id, str) or not batch_id:
            if not mapping:
                self.log.info("Anticheat runtime CLSIDs on %s: 0 of %s CLSID(s) mapped to a "
                              "wsType", server.name, dcs_int(data.get('requested')))
                return
            try:
                fingerprint = general_fingerprint(dcs_path)
                added = merge_runtime_weapons(fingerprint, mapping)
            except (OSError, ValueError) as exc:
                self.log.warning("Anticheat runtime CLSIDs on %s: could not store the map: %s",
                                 server.name, exc)
                return
            self.log.info(
                "Anticheat runtime CLSIDs on %s: %d CLSIDs mapped to a typeName, %d new "
                "(fingerprint %s)",
                server.name, len(mapping), added, fingerprint[:16])
            if added:
                state = self.states.get(server.name)
                if state is not None and self._enabled(server):
                    self._schedule_allowed_weapons_refresh(server, state)
            return
        current = self._rounds().get(server.name)
        if current is None or batch_id not in current.batches:
            self.log.debug("Anticheat runtime CLSIDs on %s: ignoring answer for stale batch %s",
                           server.name, batch_id)
            return
        requested = current.batches[batch_id]
        current.mapping.update(mapping)
        current.no_ws_type.update(clsid for clsid in requested if clsid not in mapping)
        current.pending.discard(batch_id)
        if current.pending:
            return
        await self._finish_clsid_round(server, current)

    @event(name="acAircraftStations")
    async def acAircraftStations(self, server: Server, data: dict) -> None:
        """Collect the unit-database station chunks of one acReadStations round."""
        if not self._enabled(server):
            return
        rounds = self._station_rounds()
        current = rounds.get(server.name)
        if current is None:
            self.log.debug("Anticheat runtime stations on %s: ignoring an unsolicited answer",
                           server.name)
            return
        round_id = data.get('round_id')
        if isinstance(round_id, str) and round_id and round_id != current.round_id:
            self.log.debug("Anticheat runtime stations on %s: ignoring answer for stale round %s",
                           server.name, round_id)
            return
        chunk_count = dcs_int(data.get('chunk_count'))
        if chunk_count <= 0:
            rounds.pop(server.name, None)
            self._cancel_station_timer(current)
            message = data.get('error') or 'no station data'
            state = getattr(self, 'states', {}).get(server.name)
            key = 'stations_unavailable'
            if state is not None and key in state.allowed_weapons_warned:
                self.log.debug("Anticheat runtime stations on %s: %s", server.name, message)
            else:
                if state is not None:
                    state.allowed_weapons_warned.add(key)
                self.log.warning("Anticheat runtime stations on %s: %s", server.name, message)
            self._resume_after_station_round(server)
            return
        if current.chunk_count is None:
            current.chunk_count = chunk_count
        chunk = data.get('aircraft')
        index = dcs_int(data.get('chunk_index'))
        if isinstance(chunk, dict):
            current.chunks[index] = chunk
        current.total_aircraft = max(current.total_aircraft, dcs_int(data.get('total_aircraft')))
        if current.chunk_count != chunk_count:
            # a newer dump supersedes the partial chunks of this round
            current.chunk_count = chunk_count
            current.chunks = {index: chunk} if isinstance(chunk, dict) else {}
        if len(current.chunks) < current.chunk_count:
            return
        rounds.pop(server.name, None)
        self._cancel_station_timer(current)
        stations: dict[str, list[str]] = {}
        for chunk_index in sorted(current.chunks):
            for aircraft, clsids in current.chunks[chunk_index].items():
                if not isinstance(aircraft, str) or not aircraft.strip():
                    continue
                values = stations.setdefault(aircraft.strip(), [])
                if isinstance(clsids, (list, tuple)):
                    values.extend(str(clsid) for clsid in clsids
                                  if isinstance(clsid, str) and clsid.strip())
        if not stations:
            self.log.info("Anticheat runtime stations on %s: 0 aircraft reported", server.name)
            return
        await self._finish_station_round(server, stations)

    async def _finish_station_round(self, server: Server,
                                    stations: dict[str, list[str]]) -> None:
        """Store the reassembled station map and schedule one regeneration when it changed."""
        dcs_path = self._dcs_path(server)
        if not dcs_path:
            self.log.warning("Anticheat runtime stations on %s: no DCS installation path; "
                             "nothing stored", server.name)
            return
        try:
            fingerprint = await asyncio.to_thread(general_fingerprint, dcs_path)
            changed = await asyncio.to_thread(store_aircraft_stations, fingerprint, stations)
        except (OSError, ValueError) as exc:
            self.log.warning("Anticheat runtime stations on %s: could not store the map: %s",
                             server.name, exc)
            return
        self.log.info(
            "Anticheat runtime stations on %s: %d aircraft (%d changed), %d station CLSIDs "
            "(fingerprint %s)",
            server.name, len(stations), changed,
            sum(len(clsids) for clsids in stations.values()), fingerprint[:16])
        if changed:
            state = getattr(self, 'states', {}).get(server.name)
            if state is not None and self._enabled(server):
                self._schedule_allowed_weapons_refresh(server, state)
        self._resume_after_station_round(server)

    @event(name="acSamples")
    async def acSamples(self, server: Server, data: dict) -> None:
        if not self._enabled(server):
            return
        probe_ammo, _probe_shots = self._probe(server)
        if probe_ammo:
            for row in data.get('rows') or []:
                if isinstance(row, (list, tuple)) and len(row) >= 14 and row[13]:
                    self.log.info("Anticheat probe ammo on %s: %s %s", server.name, row[0], row[13])
        state = self._state(server)
        if not state.sampling_sent:
            await self._start_sampling(server)
        mission_time = float(data.get('t') or 0.0) or None
        state.limits.update(self._parse_limits(data.get('limits')))
        state.life0.update(self._parse_life0(data.get('life0')))
        frames = self._parse(data)
        for frame in frames:
            frame.life0 = state.life0.get(frame.type, 0.0)
        for frame in frames:
            state.samples[frame.name] = state.samples.get(frame.name, 0) + 1
            state.types[frame.name] = frame.type
        for name, finding in state.detectors.feed(frames, state.limits):
            if self._detector_exempt(server, state, finding.detector):
                continue
            await self._report(server, name, finding, mission_time)
        if frames:
            for name, finding in state.detectors.flatlines():
                if self._detector_exempt(server, state, finding.detector):
                    continue
                await self._report(server, name, finding, mission_time)
        now = time.monotonic()
        if now < state.ammo_resync_until:
            return
        for name, uid, in_air, entries, aircraft_type, unit_category \
                in self._ammo_snapshots(state, data):
            findings = state.weapons.ammo_snapshot(
                now, name, uid, in_air, entries, aircraft_type, unit_category)
            for finding in findings:
                if self._detector_exempt(server, state, finding.detector):
                    continue
                await self._report(server, name, finding, mission_time)
            if state.allowed_weapons is not None:
                for finding in state.allowed_weapons.ammo_snapshot(
                        now, name, aircraft_type, entries):
                    if self._detector_exempt(server, state, finding.detector):
                        continue
                    await self._report(server, name, finding, mission_time)

    @staticmethod
    def _parse_life0(raw) -> dict[str, float]:
        """Initial hit points per aircraft type from acSamples; positive numbers only."""
        if not isinstance(raw, dict):
            return {}
        result: dict[str, float] = {}
        for type_name, value in raw.items():
            if not isinstance(type_name, str) or not type_name or isinstance(value, bool):
                continue
            if isinstance(value, (int, float)) and value > 0:
                result[type_name] = float(value)
        return result

    @staticmethod
    def _parse_limits(raw) -> dict[str, dict]:
        """DCS aircraft descriptor limits per type; numeric positive entries only."""
        if not isinstance(raw, dict):
            return {}
        result: dict[str, dict] = {}
        for type_name, values in raw.items():
            if not isinstance(type_name, str) or not isinstance(values, dict):
                continue
            clean: dict[str, float] = {}
            for key, value in values.items():
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    continue
                clean[str(key)] = float(value)
            if clean:
                result[type_name] = clean
        return result

    @staticmethod
    def _ammo_snapshots(state: ServerState, data: dict) -> list[tuple]:
        """Replace each player's ammo counts from an acSamples full ammo block.

        Entries sharing a typeName (one mount per entry in unit:getAmmo()) are summed
        into one count; the first non-negative category seen is kept.
        """
        snapshots: list[tuple] = []
        for item in data.get('ammo') or []:
            if not isinstance(item, dict):
                continue
            name = item.get('name')
            if not name:
                continue
            try:
                uid = int(item.get('uid') or 0)
                in_air = bool(int(item.get('in_air') or 0))
            except (TypeError, ValueError):
                continue
            entries = item.get('list')
            if not isinstance(entries, (list, tuple)):
                continue
            counts: dict[str, dict] = {}
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                type_name = entry.get('typeName')
                if not type_name:
                    continue
                try:
                    category = int(entry.get('category', -1))
                    count = int(entry.get('count', 0))
                except (TypeError, ValueError):
                    continue
                bucket = counts.get(type_name)
                if bucket is None:
                    counts[type_name] = {'category': category, 'count': count}
                else:
                    bucket['count'] += count
                    if bucket['category'] < 0 <= category:
                        bucket['category'] = category
            stored = state.ammo.get(name)
            if stored is None or stored['uid'] != uid:
                stored = state.ammo[name] = {'uid': uid}
            stored['in_air'] = in_air
            stored['counts'] = counts
            full = [
                {'typeName': type_name, 'category': payload['category'],
                 'count': payload['count']}
                for type_name, payload in counts.items()
            ]
            snapshots.append((name, uid, in_air, full, state.types.get(name, ''),
                              item.get('unit_category')))
        return snapshots

    @staticmethod
    def _parse(data: dict) -> list[Frame]:
        t = float(data.get('t') or 0.0)
        frames: list[Frame] = []
        for row in data.get('rows') or []:
            # 13 fields since the fuel rule needs unit id, in_air and tanker proximity;
            # 10 is accepted so a mission still running the previous sampler keeps working;
            # 14 carries the optional diagnostic ammo probe in the trailing field.
            if not isinstance(row, (list, tuple)) or len(row) not in (10, 13, 14):
                continue
            try:
                frames.append(Frame(
                    t=t,
                    name=str(row[0]),
                    type=str(row[1]),
                    fuel=float(row[2]),
                    life=float(row[3]),
                    pos=(float(row[4]), float(row[5]), float(row[6])),
                    vel=(float(row[7]), float(row[8]), float(row[9])),
                    uid=int(row[10]) if len(row) >= 13 else 0,
                    in_air=bool(int(row[11])) if len(row) >= 13 else True,
                    on_tanker=bool(int(row[12])) if len(row) >= 13 else False,
                ))
            except (TypeError, ValueError):
                continue
        return frames

    @event(name="onMissionEvent")
    async def onMissionEvent(self, server: Server, data: dict) -> None:
        if not self._enabled(server):
            return
        event_name = data.get('eventName')
        if event_name == 'S_EVENT_SHOT' and self._probe(server)[1]:
            self.log.info("Anticheat probe shot on %s: %r", server.name, data)
        if event_name == 'S_EVENT_TAKEOFF':
            await self._on_takeoff(server, data)
            return
        if event_name in ('S_EVENT_ENGINE_SHUTDOWN', 'S_EVENT_ENGINE_STARTUP'):
            initiator_data = data.get('initiator')
            if not isinstance(initiator_data, dict):
                initiator_data = {}
            uid = birth_object_id(initiator_data)
            if uid is not None:
                state = self._state(server)
                event_time = self._event_time(data)
                if event_name == 'S_EVENT_ENGINE_SHUTDOWN':
                    state.detectors.engine_shutdown(uid, event_time)
                else:
                    state.detectors.engine_startup(uid, event_time)
            return
        if event_name in ('S_EVENT_REFUELING', 'S_EVENT_REFUELING_COMPLETE'):
            initiator_data = data.get('initiator')
            if isinstance(initiator_data, dict):
                initiator = initiator_data.get('name')
                state = self.states.get(server.name)
                if initiator and state is not None:
                    state.detectors.refuel_player(initiator, self._event_time(data))
            return
        if event_name in ('S_EVENT_BIRTH', 'S_EVENT_DEAD', 'S_EVENT_PILOT_DEAD',
                          'S_EVENT_PLAYER_ENTER_UNIT', 'S_EVENT_PLAYER_LEAVE_UNIT',
                          'S_EVENT_PLAYER_ENTER_AIRCRAFT'):
            initiator_data = data.get('initiator')
            if not isinstance(initiator_data, dict):
                initiator_data = {}
            initiator = initiator_data.get('name')
            if event_name == 'S_EVENT_BIRTH' and not initiator:
                # mission-owned births carry an object id with low byte 1 (owner 1); the ME unit
                # id is a string and never used for the owner check
                owner_id = birth_object_id(initiator_data)
                if owner_id is not None and (owner_id & 0xFF) == 1:
                    return
                # an object created outside the mission: DCS raises the birth without an initiator
                await self._on_unattributed_birth(server, data)
                return
            if initiator:
                if event_name == 'S_EVENT_BIRTH' and initiator_data.get('in_air'):
                    await self._on_takeoff(server, data)
                # aircraft lifecycle event: the next sample starts a fresh flight
                state = self.states.get(server.name)
                if state is not None:
                    uid = birth_object_id(initiator_data)
                    if uid is not None and event_name in (
                            'S_EVENT_BIRTH', 'S_EVENT_DEAD', 'S_EVENT_PILOT_DEAD',
                            'S_EVENT_PLAYER_LEAVE_UNIT',
                            'S_EVENT_PLAYER_ENTER_AIRCRAFT'):
                        # respawn, unit loss or leaving the unit ends any engine-out state
                        state.detectors.clear_engine(uid)
                    state.detectors.reset_player(initiator)
            return
        if event_name not in ('S_EVENT_SHOT', 'S_EVENT_HIT', 'S_EVENT_KILL'):
            return
        initiator_data = data.get('initiator')
        if not isinstance(initiator_data, dict):
            initiator_data = {}
        initiator = event_player_name(initiator_data)
        state = self._state(server)
        weapon_data = data.get('weapon') or {}
        if not isinstance(weapon_data, dict):
            weapon_data = {}
        weapon = (weapon_data.get('name') or data.get('weapon_name')
                  or weapon_data.get('unit_type') or '')
        weapon_id = weapon_data.get('id') if 'id' in weapon_data else weapon_data.get('id_')
        await self._check_weapon_owner(server, state, data, initiator_data, initiator,
                                       weapon, weapon_id)
        if event_name == 'S_EVENT_KILL':
            return
        if not initiator:
            return
        target = data.get('target')
        if event_name == 'S_EVENT_HIT':
            if not isinstance(target, dict) or target.get('type') != 'UNIT':
                return
            self._record_immortal_hit(server, state, data, initiator, target, weapon)
        now = time.monotonic()
        if event_name == 'S_EVENT_SHOT':
            state.ledger.record_shot(now, initiator, weapon, weapon_id, event=data)
            unit_category = initiator_data.get('category')
            for finding in state.weapons.record_shot(now, initiator, weapon, unit_category):
                if self._detector_exempt(server, state, finding.detector):
                    continue
                await self._report(server, initiator, finding, self._event_time(data))
            if state.allowed_weapons is not None:
                aircraft_type = state.types.get(initiator, '')
                for finding in state.allowed_weapons.record_shot(
                        now, initiator, aircraft_type, weapon):
                    if self._detector_exempt(server, state, finding.detector):
                        continue
                    await self._report(server, initiator, finding, self._event_time(data))
            return
        findings = state.ledger.check_hit(
            now, initiator, weapon, float(data.get('distance') or 0.0),
            target.get('name') if isinstance(target, dict) else None,
            weapon_id=weapon_id, hit_event=data)
        for finding in findings:
            await self._report(server, initiator, finding, self._event_time(data))
