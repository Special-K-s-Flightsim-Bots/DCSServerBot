"""The radar reader: one Tacview telemetry subscriber per running instance, per node.

The reader runs on the node that hosts the instance (design §1): one
``core.tacview.realtime.RealtimeClient`` per instance whose Tacview real-time telemetry is enabled,
merged frame by frame into a ``TrackStore``. The master asks the node for the current picture over
the bus (``snapshot``, a ``@proxy`` call), caches that one pull for a publish interval and serves
every browser of that server from the cache (``frame_for``), so ten viewers cost one pull per tick.

Three rules hold everywhere in here:

- a client is opened for an instance only while the instance is RUNNING with its telemetry enabled;
  a stopped instance keeps its store, so the last picture stays readable and a restart resumes;
- a refused connection backs off 1, 2, 5, 10, 30, 30… seconds and says so once per state change,
  never once per attempt;
- a pull that fails is not an exception: the last picture keeps being served, marked ``stale`` with
  its age, because a blank map is worse than an old one.

The frame payload is the wire form the page streams (design §2.2): ``e`` epoch, ``st`` state,
``age`` seconds since the last merge, ``k`` keyframe, ``u`` tracks, ``g`` gone ids, ``w`` weapons.
A keyframe carries every track with its trail; a delta carries only what moved. A track carries its
callsign in ``n``, its model in ``ty`` and the map's display name in ``ty_short``.
"""

from __future__ import annotations

import asyncio
import logging
import time

from contextlib import suppress
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping

from core import Service, ServiceRegistry, Status, proxy, utils
from core.const import DEFAULT_TAG
from core.tacview.acmi import frame_from_lines
from core.tacview.models import Header
from core.tacview.realtime import DEFAULT_PORT, RealtimeClient
from core.utils.helper import deep_merge
from services.radar.bake import BakeRunner
from services.radar.packs import PackSource
from services.radar.projection import Projection, projection_for
from services.radar.tracks import CLASS_WORDS, Track, TrackStore, Weapon
from services.servicebus import ServiceBus
from services.webservice.sites import page_offered, site_file
from discord.ext import tasks

if TYPE_CHECKING:
    from core import Server

__all__ = [
    "BACKOFF",
    "CLOSED",
    "DEFAULT_TYPE_NAMES",
    "IDLE",
    "LIVE",
    "PAUSED",
    "RADAR_OFF",
    "TACVIEW_OFF",
    "OFFLINE",
    "RECONCILE_SECONDS",
    "STALE",
    "UNREACHABLE",
    "RadarFrame",
    "RadarService",
    "Reader",
    "ReaderSettings",
    "Target",
    "aerodrome_payloads",
    "backoff_delay",
    "empty_payload",
    "instance_settings",
    "mission_theatre",
    "reader_key",
    "site_gap",
    "telemetry_enabled",
    "telemetry_options",
    "type_names_of",
]

log = logging.getLogger(__name__)

#: The installation root, the parent of ``services``: ``node.config_dir`` is read against it when it
#: arrives as a relative path.
REPO = Path(__file__).resolve().parents[2]

#: Seconds between two connection attempts, by attempt number. The last value repeats forever.
BACKOFF = (1.0, 2.0, 5.0, 10.0, 30.0)

#: Seconds between two reconcile passes. An instance starts and stops at human speed; this only has
#: to be fast enough that "turning telemetry on" starts a reader without a restart.
RECONCILE_SECONDS = 10.0

#: The reader only ever connects to the instance's own machine: the telemetry port binds to
#: loopback and `node.listen_address` defaults to it too (design §1.2).
READER_HOST = "127.0.0.1"

#: Seconds a pull may take before the master gives up on a remote node and keeps its last picture.
PULL_TIMEOUT = 2

#: Reader and store states. ``live`` and ``unreachable`` are the reader's own; ``offline`` means the
#: instance is not running, ``off`` that its telemetry is disabled, ``idle`` that the operator routes
#: telemetry elsewhere, ``closed`` that the service shut down. ``stale`` is only ever stamped by the
#: master, on a pull that failed.
LIVE = "live"
UNREACHABLE = "unreachable"
STALE = "stale"
OFFLINE = "offline"
PAUSED = "paused"
CLOSED = "closed"
IDLE = "idle"
#: Two different switches read as the same silence on the page, and "tacview off" beside a server
#: that has Tacview on is the sort of answer that cannot be acted on. They are named apart.
RADAR_OFF = "radar off"
TACVIEW_OFF = "tacview off"


def backoff_delay(attempt: int) -> float:
    """Seconds to wait after *attempt* consecutive failures: 1, 2, 5, 10, 30, 30, …"""
    return BACKOFF[min(max(attempt, 0), len(BACKOFF) - 1)]


def _number(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _integer(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _metres(value: float | None) -> int | None:
    """A coordinate to the metre, the rounding a frame uses for every position."""
    return None if value is None else int(round(value))


def _trail_metres(value: float) -> int:
    """A trail point to 10 m: 15 samples of metre precision would cost more than the trail is worth."""
    return int(round(value / 10.0)) * 10


# --------------------------------------------------------------------------- #
# Configuration


def instance_settings(config: Mapping[str, Any], node_name: str, instance_name: str) -> dict:
    """One instance's effective settings: ``DEFAULT`` merged under this node's block.

    Read from the service's own document, never through ``get_config(server)``: an instance that is
    stopped has no ``Server`` to hand over, and its settings still decide whether it will be read.
    """
    node_block = config.get(node_name, config)
    specific = node_block.get(instance_name) if isinstance(node_block, Mapping) else None
    if not isinstance(specific, Mapping):
        specific = {}
    default = config.get(DEFAULT_TAG) or {}
    return dict(deep_merge(dict(default), dict(specific)))


def telemetry_options(instance: Any) -> dict:
    """The instance's ``plugins.Tacview`` options, read the way the Tacview extension writes them.

    The extension keeps them on the running server (``server.options['plugins']['Tacview']``), so a
    stopped instance has none — which is exactly the instance no reader is wanted for. An empty
    answer means the Tacview plugin is not installed on that server, not that it uses defaults.
    """
    server = getattr(instance, "server", None)
    if server is None:
        return {}
    plugins = getattr(server, "options", None) or {}
    block = (plugins.get("plugins") or {}).get("Tacview") or {}
    return dict(block)


def telemetry_enabled(options: Mapping[str, Any]) -> bool:
    """Whether DCS exports real-time telemetry for a server carrying these options.

    Both switches matter: the module can be off while the telemetry key still reads ``true``.
    """
    if not options:
        return False
    if not bool(options.get("tacviewModuleEnabled", True)):
        return False
    return bool(options.get("tacviewRealTimeTelemetryEnabled", True))


@dataclass(slots=True, frozen=True)
class Target:
    """Where and how to reach one instance's telemetry stream."""

    port: int
    password: str | None = None


@dataclass(slots=True, frozen=True)
class ReaderSettings:
    """The per-instance knobs the reader and the publisher honour."""

    sample_hz: float = 5.0
    publish_hz: float = 1.0
    keyframe_ticks: int = 10
    trail_samples: int = 15
    trail_seconds: float = 2.0
    weapon_ttl: float = 30.0
    weapon_max: int = 2000
    weapons_enabled: bool = True
    #: DCS name -> display name, layered over ``DEFAULT_TYPE_NAMES``
    type_names: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_config(cls, settings: Mapping[str, Any]) -> "ReaderSettings":
        weapons = settings.get("weapons")
        if not isinstance(weapons, Mapping):
            weapons = {}
        return cls(
            sample_hz=max(0.0, _number(settings.get("sample_hz"), 5.0)),
            publish_hz=max(0.0, _number(settings.get("publish_hz"), 1.0)),
            keyframe_ticks=max(1, _integer(settings.get("keyframe_ticks"), 10)),
            trail_samples=max(1, _integer(settings.get("trail_samples"), 15)),
            trail_seconds=max(0.0, _number(settings.get("trail_seconds"), 2.0)),
            weapon_ttl=max(0.0, _number(weapons.get("ttl_seconds"), 30.0)),
            weapon_max=max(0, _integer(weapons.get("max"), 2000)),
            weapons_enabled=bool(weapons.get("enabled", True)),
            type_names=type_names_of(settings),
        )

    @property
    def publish_interval(self) -> float:
        """Seconds one published frame is served from the cache; ``0`` publishes on every pull."""
        return 1.0 / self.publish_hz if self.publish_hz > 0 else 0.0


def mission_theatre(instance: Any) -> str | None:
    """The theatre name of the mission an instance has loaded, or ``None``.

    Read from the mission the server reports (``current_mission.map``), never from the ``.miz``:
    this runs on every reconcile pass, and parsing an archive each time would be a copy of it. An
    instance that is not running reports no mission, which is also the instance no reader is opened
    for.
    """
    mission = getattr(getattr(instance, "server", None), "current_mission", None)
    name = getattr(mission, "map", None)
    return str(name) if name else None


def reader_key(server: Any) -> str:
    """The key a reader is filed under: the instance name, which survives a server rename."""
    instance = getattr(server, "instance", None)
    return getattr(instance, "name", None) or getattr(server, "name", "")


# --------------------------------------------------------------------------- #
# Frames


def empty_payload(state: str, *, keyframe: bool = True) -> dict:
    """A frame with nothing in it: an instance that is off, idle or not running."""
    return {"e": 0, "st": state, "age": 0.0, "k": bool(keyframe), "u": [], "g": [], "w": [], "a": []}


def track_payload(track: Track, *, trail: bool = False,
                  type_names: Mapping[str, str] | None = None) -> dict:
    """One track in the wire form; the trail is sent on keyframes only (design §2.2).

    ``n`` is the CALLSIGN (the pilot, else the group), never the unit's type name; ``ty`` is the
    model and ``ty_short`` its display name. All three travel on every track, an enemy's included:
    the fog strips ``n``/``g``/``p`` and leaves the type.
    """
    model = model_name(track.kind)
    payload = {
        "id": track.id,
        "x": _metres(track.x),
        "z": _metres(track.z),
        "alt": _metres(track.alt),
        "hdg": None if track.hdg is None else int(round(track.hdg)) % 360,
        "c": track.color,
        "k": model,
        # the drawing class (air / rotary / ship / ground), which the model name in ``k`` is not
        "cat": track.category,
        # what the labels print: the model, and the model's display name
        "ty": model,
        "ty_short": short_type(model, type_names),
        "s": track.side,
        "n": track.callsign,
        "g": track.group,
        "p": track.pilot,
    }
    if track.spd is not None:
        payload["spd"] = round(track.spd)
    if track.vs is not None:
        payload["vs"] = track.vs
    if track.fuel is not None:
        payload["fuel"] = round(track.fuel)
    if trail:
        payload["t"] = [[_trail_metres(x), _trail_metres(z)] for x, z in track.trail]
    return payload


def model_name(kind: str | None) -> str:
    """The model, or nothing at all when the chain named only a class.

    ``FixedWing``, ``Vehicle``, ``Ship`` and their kind are what the symbol already says: a label
    that repeats them is noise, and one that repeats them *instead of* the model is a bug the
    controller cannot work around.
    """
    text = str(kind or "").strip()
    return "" if text.casefold() in CLASS_WORDS else text


#: DCS name -> the name the map prints under a symbol, for the types whose own name is not the one a
#: controller says. ``radar.yaml``'s ``type_names:`` overrides and extends this set.
DEFAULT_TYPE_NAMES = {
    "FA-18C_hornet": "F/A-18",
    "F-16C_50": "F-16C",
    "F-15ESE": "F-15E",
    "A-10C_2": "A-10C",
    "AH-64D_BLK_II": "AH-64D",
    "M-2000C": "Mirage 2000",
    "MiG-21Bis": "MiG-21",
    "CV_1143_5": "Kuznetsov",
}


def type_names_of(settings: Mapping[str, Any]) -> dict[str, str]:
    """The ``type_names:`` map of one instance's settings, as DCS name -> display name.

    A blank key or value is dropped: an empty label is worse than the fallback.
    """
    block = settings.get("type_names") if isinstance(settings, Mapping) else None
    if not isinstance(block, Mapping):
        return {}
    return {str(key).strip(): str(value).strip()
            for key, value in block.items() if str(key).strip() and str(value).strip()}


def short_type(kind: str | None, type_names: Mapping[str, str] | None = None) -> str:
    """The display name of a model: the configured alias, else the name without its variant suffix.

    ``FA-18C_hornet`` -> ``F/A-18`` (alias), ``T-72B3_2011`` -> ``T-72B3`` (before the ``_``),
    ``F-86F Sabre`` -> ``F-86F`` (first word, no ``_``). An unknown name falls through to the
    fallback rather than raising: the label is never worth an exception.
    """
    text = model_name(kind)
    if not text:
        return ""
    names = {**DEFAULT_TYPE_NAMES, **{str(key).strip(): str(value).strip()
                                      for key, value in (type_names or {}).items()}}
    alias = names.get(text)
    if alias:
        return alias
    if "_" in text:
        return text.split("_", 1)[0]
    return text.split()[0]


def weapon_payload(weapon: Weapon) -> dict:
    """One transient object in the wire form."""
    return {
        "id": weapon.id,
        "x": _metres(weapon.x),
        "z": _metres(weapon.z),
        "alt": _metres(weapon.alt),
        "c": weapon.color,
        "k": weapon.kind,
        "s": weapon.side,
    }


def aerodrome_payloads(store: TrackStore) -> list[dict]:
    """Every aerodrome's world position and elevation, as the wire carries them.

    The fog rule cuts tracks by side, and an aerodrome is a coalition static: a viewer whose rule
    keeps only its own aircraft receives the aircraft and not the field under it. The elevations
    therefore travel as their own list, beside the tracks, on a keyframe.
    """
    return [{"x": _metres(track.x), "z": _metres(track.z), "alt": _metres(track.alt)}
            for track in store.aerodromes()]


@dataclass(slots=True)
class RadarFrame:
    """One published frame of one server: the cache entry every connection of that server shares."""

    server: str
    instance: str
    epoch: int
    state: str
    age: float
    keyframe: bool
    tick: int
    at: float
    payload: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# The reader


def _has_deletion(body: list[str]) -> bool:
    """Whether a frame's body carries an object deletion.

    The scan is textual and deliberately loose: a line whose first non-space character is ``-``
    counts, so a stray leading space still flags the frame. A false positive costs one parse; a
    false negative drops the line that removes an object from the picture.
    """
    return any(line.lstrip().startswith("-") for line in body)


class Reader:
    """One instance's telemetry subscription: connect, back off, merge frames into a store.

    ``run`` is the whole loop: a session that ends — a refused handshake, a dropped stream, a
    parsing fault — falls back to the backoff and tries again. Only ``close`` ends it for good, and
    the store it merged into survives ``close`` so a restarted instance keeps its last picture.
    """

    def __init__(self, instance_name: str, target: Target, settings: ReaderSettings, *,
                 theatre: str | None = None,
                 store: TrackStore | None = None,
                 client_factory: Callable[..., Any] = RealtimeClient,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] = asyncio.sleep) -> None:
        self.instance = instance_name
        self.target = target
        self.settings = settings
        #: the theatre the mission runs on, which decides how a position that arrives only as
        #: latitude and longitude is projected onto the map
        self.theatre = theatre
        self.store = store or TrackStore(trail_samples=settings.trail_samples,
                                         trail_seconds=settings.trail_seconds,
                                         weapon_ttl=settings.weapon_ttl,
                                         weapon_max=settings.weapon_max,
                                         projection=self._projection())
        self.state = OFFLINE
        self.header: Header | None = None
        self._client_factory = client_factory
        self._clock = clock
        self._sleep = sleep
        self._task: asyncio.Task | None = None
        self._client: Any = None
        self._attempt = 0
        self._closed = False
        self._sampled: float | None = None
        #: what the last published frame already carried, so a delta can name what moved
        self._published: dict[int, tuple] = {}
        self._published_weapons: set[int] = set()
        self._published_aerodromes: list[dict] | None = None
        self._published_epoch: int | None = None

    # -- lifecycle ---------------------------------------------------------- #

    def _projection(self) -> Projection | None:
        """The projection of ``self.theatre``, or ``None`` when there is none to use.

        An unknown theatre name is not fatal: the store then keeps reporting the latitude and
        longitude it was given, which is what it did before any projection was passed in.
        """
        if not self.theatre:
            return None
        try:
            return projection_for(self.theatre)
        except KeyError:
            log.warning(f"Radar: {self.instance}: no projection for theatre {self.theatre!r}; a "
                        f"position that arrives only as latitude and longitude stays unplaced.")
            return None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start (or restart) the subscription; a second call on a live reader does nothing."""
        if self.running:
            return
        self._closed = False
        self._task = asyncio.create_task(self.run())

    async def close(self, state: str = CLOSED) -> None:
        """Stop the subscription and keep the store."""
        self._closed = True
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        client, self._client = self._client, None
        if client is not None:
            with suppress(Exception):
                await client.close()
        self._note(state, f"Radar: {self.instance}: telemetry reader closed ({state}).")

    async def run(self) -> None:
        """Connect, merge, and back off until closed. Never returns by itself."""
        while not self._closed:
            await self._cycle()
            if self._closed:
                return
            delay = backoff_delay(self._attempt)
            self._attempt += 1
            if self.state == UNREACHABLE:
                log.debug(f"Radar: {self.instance}: retrying telemetry in {delay:.0f} s.")
            await self._sleep(delay)

    async def _cycle(self) -> None:
        client = self._client_factory(host=READER_HOST, port=self.target.port,
                                      password=self.target.password, client_name="Radar")
        self._client = client
        try:
            await client.connect()
            header = await client.header()
            self.header = header
            self.store.load(header)
            self._attempt = 0
            self._sampled = None
            self._published = {}
            self._published_weapons = set()
            self._published_aerodromes = None
            self._published_epoch = None
            self._note(LIVE, f"Radar: {self.instance}: telemetry live on {READER_HOST}:"
                             f"{self.target.port}.")
            async for offset, body in client.frame_texts():
                if self._closed:
                    break
                if self._sampled_now(offset, _has_deletion(body)):
                    self.store.apply(frame_from_lines(offset, body), now=self._clock())
            else:
                # the stream ended by itself: a stopped exporter, a dropped socket, a new mission
                self._note(UNREACHABLE, f"Radar: {self.instance}: telemetry stream ended, "
                                        f"reconnecting with backoff.")
        except ConnectionError as ex:
            self._note(UNREACHABLE, f"Radar: {self.instance}: telemetry unreachable on "
                                    f"{READER_HOST}:{self.target.port} ({ex}); retrying with "
                                    f"backoff 1, 2, 5, 10, 30 s.")
        except asyncio.CancelledError:
            raise
        except Exception as ex:  # noqa: BLE001 - any failure of the read loop is the same story
            # a reader that keeps throwing must not keep advertising live: the page said CONNECTED
            # over a still picture while the traceback went to the log and nowhere else
            self._note(UNREACHABLE, f"Radar: {self.instance}: telemetry reader failed ({ex}); "
                                    f"retrying with backoff.")
            log.exception(f"Radar: {self.instance}: telemetry reader failed; retrying with backoff.")
        finally:
            self._client = None
            with suppress(Exception):
                await client.close()

    def _sampled_now(self, offset: float, has_deletion: bool) -> bool:
        """Whether the frame at *offset* reaches the store.

        The stream arrives faster than ``sample_hz`` asks for; a deletion is never sampled away,
        because an id that is gone must leave on the frame that said so.
        """
        if has_deletion:
            self._sampled = offset
            return True
        if self.settings.sample_hz <= 0:
            return True
        if self._sampled is None or offset < self._sampled:
            # an offset that goes backwards is a new recording (a restarted mission, a fresh
            # export): it must reach the store, which is the only place an epoch is raised —
            # rejecting it left the store frozen until the new offset climbed past the old one
            self._sampled = offset
            return True
        if offset - self._sampled >= 1.0 / self.settings.sample_hz:
            self._sampled = offset
            return True
        return False

    def _note(self, state: str, message: str) -> None:
        """Record a state change and say it once — a retry loop must not become a log loop."""
        if state == self.state:
            return
        self.state = state
        if state in (UNREACHABLE, STALE):
            log.warning(message)
        else:
            log.info(message)

    # -- reading ------------------------------------------------------------ #

    def snapshot(self, *, keyframe: bool = False) -> dict:
        """The current picture, as the frame payload the master caches.

        A keyframe carries every track with its trail, every weapon, and no ``gone`` list (nothing
        is gone from a picture nobody has drawn yet). A delta carries the tracks whose position
        moved since the previous publish, the ids that left, and the weapons that are new.
        """
        store = self.store
        full = keyframe or self._published_epoch is None or self._published_epoch != store.epoch
        payload: dict[str, Any] = {
            "e": store.epoch,
            "st": self.state,
            "age": round(store.age(self._clock()), 1),
            "k": full,
            "u": [],
            "g": [],
            "w": [],
        }
        clock = self.clock_text()
        if clock:
            payload["clock"] = clock
        bases = aerodrome_payloads(store)
        if full:
            payload["u"] = [track_payload(track, trail=True,
                                          type_names=self.settings.type_names)
                            for track in store.tracks.values()]
            payload["a"] = bases
        else:
            payload["u"] = [track_payload(track, type_names=self.settings.type_names)
                            for object_id, track in store.tracks.items()
                            if self._published.get(object_id) != _mark(track)]
            payload["g"] = [object_id for object_id in self._published
                            if object_id not in store.tracks]
            # a field spawned mid-mission is new ground the page does not know: a keyframe is the
            # only thing that would carry it, so a changed list rides the delta instead
            if bases != self._published_aerodromes:
                payload["a"] = bases
        if self.settings.weapons_enabled:
            if full:
                payload["w"] = [weapon_payload(weapon) for weapon in store.weapons.values()]
            else:
                payload["w"] = [weapon_payload(weapon) for object_id, weapon
                                in store.weapons.items()
                                if object_id not in self._published_weapons]
        self._remember()
        return payload

    def clock_text(self) -> str:
        """The live mission clock from the telemetry time axis, or ``""`` before the first header."""
        if self.header is None or getattr(self.header, "reference_time", None) is None:
            return ""
        offset = float(getattr(self.store, "last_offset", 0.0) or 0.0)
        moment = self.header.reference_time + timedelta(seconds=round(offset))
        return moment.strftime("%H:%M:%S")

    def _remember(self) -> None:
        """Record what this payload carried, so the next delta is measured against it."""
        self._published = {object_id: _mark(track)
                           for object_id, track in self.store.tracks.items()}
        self._published_weapons = set(self.store.weapons)
        self._published_aerodromes = aerodrome_payloads(self.store)
        self._published_epoch = self.store.epoch


def _mark(track: Track) -> tuple:
    """The values that make a track "moved": a delta is only worth sending when one of them changed."""
    return (_metres(track.x), _metres(track.z), _metres(track.alt),
            None if track.hdg is None else int(round(track.hdg)), track.color)


# --------------------------------------------------------------------------- #
# The service


def site_gap(config_dir) -> str:
    """Why no site block could be read under *config_dir*: the file is absent, or unreadable.

    The sentence names the file, so an operator reading the start line knows whether to create
    ``config/site.yaml`` or whether theirs exists and is broken.
    """
    path = site_file(config_dir)
    if not path.is_file():
        return f"there is no site file at {path}"
    return f"the site file at {path} could not be read"


@ServiceRegistry.register(depends_on=[ServiceBus])
class RadarService(Service):
    """Per-node reader lifecycle, per-instance store, single-flight pull, publish cache."""

    def __init__(self, node):
        super().__init__(node=node, name="Radar")
        #: instance name -> reader. A reader of a stopped instance stays here, closed, with its store.
        self._readers: dict[str, Reader] = {}
        #: instance name -> why it has no running reader, so the state is reported and logged once.
        self._reasons: dict[str, str] = {}
        #: server name -> the frame served until its publish interval elapses
        self._frames: dict[str, RadarFrame] = {}
        #: server name -> the pull in flight, shared by every caller that arrives meanwhile
        self._inflight: dict[str, asyncio.Future] = {}
        #: server name -> the last state reported, so a warning appears on a change and not per tick
        self._states: dict[str, str] = {}
        self._clock: Callable[[], float] = time.monotonic
        #: the two I/O seams of a reader, so a test drives the loop without a socket and without
        #: waiting out a backoff
        self._client_factory: Callable[..., Any] = RealtimeClient
        self._sleep: Callable[[float], Any] = asyncio.sleep
        self._ticked = False
        #: set when no site offers the radar page: the service keeps its registration but reads
        #: nothing, schedules nothing and bakes nothing.
        self._idle = False
        #: the site gate's answer for this start: ``True`` a site offers the page, ``False`` none
        #: does, ``None`` no site block is readable here. Only ``True`` ever spends a bake.
        self._page_offered: bool | None = None
        #: the one-shot background bake of this start, kept so it is not garbage-collected
        self._bake_task: asyncio.Task | None = None
        #: True once the bake has been decided for this run (see ``_start_bake``)
        self._bake_started = False

    # -- lifecycle ---------------------------------------------------------- #

    async def start(self, *args, **kwargs):
        await super().start()
        config_dir = self.config_root()
        offered = self._page_offered = page_offered(config_dir, "radar")
        if offered is False:
            self._idle = True
            log.debug("Radar: no enabled site offers the radar page - the service stays idle. "
                      "Add 'radar' to a site's menu to turn the moving map on.")
            return
        if offered is None:
            # no site block here: this node cannot know the page is wanted, and a bake is gigabytes
            # of CPU spent on a guess. The reader still runs — a node that holds no site block is
            # still the node that reads its own telemetry.
            log.debug("Radar: %s, so the radar tiles are not baked at this start; the reader still "
                      "reads telemetry until a site block offers the page.", site_gap(config_dir))
            utils.safe_start(self.schedule)
            return
        self._report()
        utils.safe_start(self.schedule)
        log.debug("Radar: an enabled site offers the radar page - the reader starts.")
        if not self._settings().get("auto_bake", True):
            log.debug("Radar: auto_bake is off in radar.yaml - the tiles are not baked at this start.")
            return
        log.debug("Radar: service starting - tiles root %s, auto_bake on. No services/radar.yaml "
                  "is required; every value has a default.", self.tiles_root())
        self._start_bake()

    def config_root(self) -> Path:
        """The bot's config directory as an absolute path: ``<install>/config``.

        ``node.config_dir`` defaults to the relative string ``config``, and a relative path is
        resolved against the process' working directory — the site file would then be looked for
        wherever the bot happened to be started. A relative config dir is anchored at the
        installation root instead.
        """
        declared = Path(self.node.config_dir or "config")
        if not declared.is_absolute():
            declared = REPO / declared
        return declared.resolve()

    def _start_bake(self) -> None:
        """Kick the background bake once, unless it is already running or was decided."""
        if not self._bake_started and (self._bake_task is None or self._bake_task.done()):
            self._bake_started = True
            self._bake_task = asyncio.create_task(self._autobake())

    def _settings(self) -> dict:
        """The service block this node runs with: ``DEFAULT`` merged with the node's own."""
        settings = dict(self.locals.get(DEFAULT_TAG) or {})
        settings.update(self.locals.get(self.node.name) or {})
        return settings

    def tiles_root(self) -> Path:
        """``<install>/<theatre_assets>`` — where the baked tiles are served from, absolute."""
        name = str(self._settings().get("theatre_assets") or "radar")
        # anchored at the config root, which is absolute even when `config_dir` arrived relative:
        # a root resolved against the process' working directory would land the tiles where the
        # page never looks
        return (self.config_root().parent / name).resolve()

    async def _autobake(self) -> None:
        """Bake the tiles of every installed theatre this node has no tiles for; never raises.

        Runs once per start, in a child process (see ``services.radar.bake``), so the bot keeps
        serving while gigabytes of map are cut. A restart resumes: the plan is recomputed from
        disk, and the bake's own cache means only what is missing is fetched again.
        """
        try:
            url = str(self._settings().get("packs_url") or "").strip()
            packs = PackSource(url) if url else None
            source = str(self._settings().get("tiles_source") or "natural_earth")
            runner = BakeRunner(self.node, self.tiles_root(), packs=packs, source=source)
            jobs = runner.jobs()
            if not jobs:
                if not runner.installs():
                    # services start before the instances are read from servers.yaml: nothing to
                    # look at yet, so the next reconcile pass tries again instead of giving up
                    self._bake_started = False
                    log.info("Radar bake: no instance or installation is known yet - retrying once "
                             "this node has one.")
                    return
                log.info("Radar bake: nothing to build. Either every theatre installed on this node "
                         "already has tiles, or DCS/installation in nodes.yaml names a directory with "
                         "no Mods/terrains (tiles root: %s).", self.tiles_root())
                return
            log.info("Radar bake: building %s into %s. The first run downloads its map sources, so it "
                     "takes a while; the page says the base is being built until it is done.",
                     ", ".join(job.theatre for job in jobs), self.tiles_root())
            done = await runner.ensure_all()
            if done:
                log.info("Radar bake: %d theatre(s) built. Reload the map page to see the base.",
                         done)
        except Exception:  # noqa: BLE001 - a failed bake must not take the service down
            log.exception("Radar bake: the background build failed; the next start retries.")

    async def stop(self, *args, **kwargs):
        if self._bake_task is not None and not self._bake_task.done():
            self._bake_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._bake_task
            self._bake_task = None
        if self.schedule.is_running():
            await utils.safe_cancel(self.schedule)
        for name in list(self._readers):
            await self._readers[name].close(state=CLOSED)
        await super().stop()

    def _report(self) -> None:
        """Name every instance this node reads, or say that it reads none.

        A service that reads nothing looks exactly like one that has stopped reading: nothing is
        published and no line appears anywhere.
        """
        configured = []
        for name in sorted(self.node.instances or {}):
            settings = instance_settings(self.locals, self.node.name, name)
            if settings.get("enabled", False):
                configured.append(name)
        if not configured:
            log.warning("Radar: no instance in services/radar.yaml has 'enabled: true' - "
                        "no telemetry is read on this node.")
            return
        for name in configured:
            log.debug(f"Radar: reading telemetry of {name} when its server runs.")

    # -- reconciliation ----------------------------------------------------- #

    @tasks.loop(seconds=RECONCILE_SECONDS)
    async def schedule(self):
        await self.tick()

    async def tick(self) -> None:
        """One reconcile pass. Never raises: a raising task loop stops for good."""
        if getattr(self, "_idle", False):
            return
        if getattr(self, "_page_offered", None) is True and self._settings().get("auto_bake", True):
            # a service starts before the node has read its instances, so the bake is retried here
            self._start_bake()
        if not self._ticked:
            self._ticked = True
            log.debug("Radar: reconcile running.")
        try:
            await self.reconcile()
        except Exception:
            log.exception("Radar: reconcile failed; the next tick runs as scheduled.")

    async def reconcile(self) -> None:
        """Bring the readers in line with the instances that are running right now.

        One reader per RUNNING instance whose telemetry is enabled; a stopped instance has its
        client closed and its store kept; an instance that comes back reuses that store. A reader
        whose port or password changed is replaced, because a client cannot be re-pointed.
        """
        instances = dict(self.node.instances or {})
        for name in sorted(instances):
            instance = instances[name]
            settings = instance_settings(self.locals, self.node.name, name)
            reason = self._stand_down(instance, settings)
            reader = self._readers.get(name)
            if reason is not None:
                self._reason(name, reason)
                if reader is not None and (reader.running or reader.state != reason):
                    await reader.close(state=reason)
                continue
            target = self._target(settings, telemetry_options(instance))
            theatre = mission_theatre(instance)
            self._reasons.pop(name, None)
            # a client cannot be re-pointed and a store cannot be re-projected, so a port or a
            # theatre change means a new reader
            if reader is not None and (reader.target != target or reader.theatre != theatre):
                await reader.close(state=OFFLINE)
                reader = None
            if reader is None:
                reader = Reader(name, target, ReaderSettings.from_config(settings),
                                theatre=theatre,
                                client_factory=self._client_factory, sleep=self._sleep)
                self._readers[name] = reader
            if not reader.running:
                reader.start()
                log.debug(f"Radar: {name}: reading telemetry on {READER_HOST}:{target.port}.")
        # an instance that is gone from this node keeps no reader at all
        for name in [key for key in self._readers if key not in instances]:
            reader = self._readers.pop(name)
            await reader.close(state=CLOSED)

    def _stand_down(self, instance: Any, settings: Mapping[str, Any]) -> str | None:
        """Why no reader is opened for this instance, or ``None`` when one is wanted.

        PAUSED is not RUNNING: a paused server sends no frames, and a client sitting on a silent
        socket is a socket held for nothing.
        """
        if not settings.get("enabled", False):
            # radar.yaml does not enable this instance; nothing to do with the mission's Tacview
            return RADAR_OFF
        if settings.get("host"):
            # telemetry is routed to another host: this node's reader stands down by config
            return IDLE
        server = getattr(instance, "server", None)
        if server is None or getattr(server, "status", None) != Status.RUNNING:
            if (server is not None and getattr(server, "status", None) == Status.PAUSED
                    and getattr(server, "current_mission", None) is not None):
                return PAUSED
            return OFFLINE
        if not telemetry_enabled(telemetry_options(instance)):
            # the mission's own Tacview module / real-time telemetry switch is off
            return TACVIEW_OFF
        return None

    def _target(self, settings: Mapping[str, Any], options: Mapping[str, Any]) -> Target:
        """The instance's own telemetry port and password, with ``radar.yaml``'s port as override."""
        port = settings.get("port")
        try:
            port = int(port) if port else int(options.get("tacviewRealTimeTelemetryPort",
                                                          DEFAULT_PORT))
        except (TypeError, ValueError):
            log.warning(f"Radar: telemetry port {port!r} is not a number; using {DEFAULT_PORT}.")
            port = DEFAULT_PORT
        password = options.get("tacviewRealTimeTelemetryPassword") or None
        return Target(port=port, password=str(password) if password else None)

    def _reason(self, name: str, reason: str) -> None:
        """Record why an instance has no reader, and say it when it changes."""
        if self._reasons.get(name) == reason:
            return
        self._reasons[name] = reason
        log.debug(f"Radar: {name}: no telemetry reader ({reason}).")

    def page_settings(self, server: Any = None) -> dict:
        """The effective ``radar.yaml`` settings for page-side reads: the ``viewers`` policy, the
        stream cap, the tile root.

        The web service holds its own ``webservice.yaml`` and never loads this document, so a page
        that read its settings from the application alone read EMPTY defaults — which is how a
        ``viewers.gci`` block sat in a working config while the page kept the mission's ceiling.
        """
        node = getattr(getattr(server, "node", None), "name", None) or self.node.name
        return instance_settings(self.locals, node,
                                 reader_key(server) if server is not None else "")

    # -- reading one server ------------------------------------------------ #

    @proxy(timeout=PULL_TIMEOUT)
    async def snapshot(self, server: Server, *, keyframe: bool = False) -> dict:
        """This node's current picture of one server, as a frame payload.

        It answers on the node that owns the instance: a remote caller reaches it over the bus and
        the resolved ``server`` is that node's own object. Never raises for a missing reader — an
        instance that is off simply answers with an empty frame in the right state.
        """
        reader = self._readers.get(reader_key(server))
        if reader is None:
            return empty_payload(self._reasons.get(reader_key(server), OFFLINE),
                                 keyframe=keyframe)
        return reader.snapshot(keyframe=keyframe)

    def current_clock(self, server: Any = None) -> str:
        """The telemetry clock of *server*'s current picture, or ``""`` when there is none yet."""
        if server is None:
            return ""
        key = reader_key(server)
        reader = self._readers.get(key)
        if reader is not None:
            clock = reader.clock_text()
            if clock:
                return clock
        held = self._frames.get(key)
        if held is not None:
            return str((getattr(held, "payload", None) or {}).get("clock") or "")
        return ""

    # -- publishing --------------------------------------------------------- #

    async def frame_for(self, server: Server, *, keyframe: bool = False) -> RadarFrame:
        """The frame to send now, pulled at most once per publish interval and never raising.

        Every caller that arrives inside one interval — or while a pull is in flight — shares the
        one pull, which is what keeps ten viewers of one remote server from costing ten RPCs a tick.
        ``keyframe`` forces a full picture: the first frame of every connection is one.
        """
        key = reader_key(server)
        settings = ReaderSettings.from_config(
            instance_settings(self.locals, server.node.name, key))
        now = self._clock()
        held = self._frames.get(key)
        if not keyframe and held is not None and now - held.at < settings.publish_interval:
            return held
        pending = self._inflight.get(key)
        if pending is None:
            pending = asyncio.ensure_future(self._refresh(key, server, settings, keyframe))
            self._inflight[key] = pending
            pending.add_done_callback(lambda _future, name=key: self._inflight.pop(name, None))
        return await pending

    async def _refresh(self, key: str, server: Server, settings: ReaderSettings,
                       keyframe: bool) -> RadarFrame:
        previous = self._frames.get(key)
        tick = 0 if previous is None else previous.tick + 1
        forced = keyframe or previous is None or (
            settings.keyframe_ticks > 0 and tick % settings.keyframe_ticks == 0)
        try:
            payload = await self.snapshot(server, keyframe=forced)
        except Exception as ex:
            # A failed pull is not the caller's error: the last picture keeps being served, marked
            # stale with its age, because a blank map is worse than a second-old one.
            now = self._clock()
            age = 0.0 if previous is None else now - previous.at
            state = UNREACHABLE if previous is None else STALE
            payload = dict(previous.payload) if previous is not None else empty_payload(state)
            payload["st"] = state
            payload["age"] = round(age, 1)
            payload["k"] = False
            self._note(key, state, f"Radar: {key}: no answer from the node ({ex}); serving the "
                                   f"last picture, {age:.1f} s old.")
            return self._publish(key, server, 0 if previous is None else previous.epoch, state,
                                 age, False, tick, now, payload)
        forced = bool(payload.get("k")) or forced
        state = str(payload.get("st") or LIVE)
        age = _number(payload.get("age"), 0.0)
        epoch = _integer(payload.get("e"), 0)
        self._note(key, state, f"Radar: {key}: {state}.")
        # stamped AFTER the pull: a pull that takes as long as the interval itself would otherwise
        # make the cache miss on every caller, so each viewer paid its own round trip
        return self._publish(key, server, epoch, state, age, forced, tick, self._clock(), payload)

    def _publish(self, key: str, server: Server, epoch: int, state: str, age: float,
                 keyframe: bool, tick: int, now: float, payload: dict) -> RadarFrame:
        frame = RadarFrame(server=str(getattr(server, "name", key)), instance=key, epoch=epoch,
                           state=state, age=age, keyframe=keyframe, tick=tick, at=now,
                           payload=payload)
        self._frames[key] = frame
        return frame

    def _note(self, key: str, state: str, message: str) -> None:
        """One warning per state change, not one per publish tick."""
        if self._states.get(key) == state:
            return
        self._states[key] = state
        if state in (UNREACHABLE, STALE):
            log.warning(message)
        else:
            log.debug(message)
