"""The radar track store: the live state of one server's telemetry, merged frame by frame.

``TrackStore`` is a pure state machine over the frames ``core.tacview`` produces — the same
``Frame``/``Header`` objects a recording and a real-time client both yield. It opens no socket, runs
no task and touches no database. Every position and every deadline is measured in the frame stream's
own offsets, so a replay and a live feed drive it identically; the wall clock is read only to stamp
``updated``.

Four rules hold everywhere in here:

- a frame is a *delta*, never a snapshot: a property that a line omits keeps its previous value;
- the latest state is one object per id, and the trail is a ring buffer of positions beside it;
- an id leaves the store when the stream says ``-<id>``, never because it stopped moving — DCS sends
  nothing for a parked aircraft, which is still on the map;
- a mission is an *epoch*: everything is dropped and the counter moves, because an id from the old
  mission must never be drawn over the new one.

Coordinates: ``T=`` field 1 is longitude and field 2 latitude *relative to the preamble's*
``ReferenceLongitude``/``ReferenceLatitude``; fields 7 and 8 (``U``/``V``) are DCS world metres,
``U`` east (the store's ``z``) and ``V`` north (the store's ``x``). A line that carries no ``U``/``V``
carries the absolute latitude/longitude instead, and a store built with a ``projection`` derives
``x``/``z`` from those through the same transverse Mercator the map draws with, so an object that
never reports world metres still has a position to be drawn at. Without a projection such a line
leaves ``x``/``z`` unset.

Naming: ``Name`` is the unit's type name, so the model is the ``Type`` chain's own last non-class
word when it has one and that ``Name`` otherwise. The callsign is ``Pilot`` when it is a real name
and ``Group`` when it is not (see ``callsign_of``).
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Protocol

from core.tacview.models import Frame, Header, ObjectUpdate
from services.radar.projection import Projection, tmerc_forward

log = logging.getLogger(__name__)

__all__ = [
    "COLOR_SIDES",
    "TRANSFORM_LAYOUTS",
    "WEAPON_TYPE_MARKERS",
    "Delta",
    "Track",
    "TrackStore",
    "Weapon",
    "callsign_of",
    "category_of",
    "model_of",
    "side_of",
]

#: The ``Color`` property names the side, and it is absolute: the exporter writes ``Coalition``
#: relative to *its own* viewpoint (a blue object reads ``Coalition=Enemies`` in a red recording),
#: so ``Coalition`` is never read. ``grey`` is terrain and neutrals, ``violet`` is what a weapon
#: export carries.
COLOR_SIDES = {
    "blue": "blue",
    "red": "red",
    "grey": "neutral",
    "violet": "weapon",
}

#: ``Type`` fragments that mark an object as transient: a gun burst is hundreds of them, so they are
#: kept in ``weapons`` (TTL, hard cap) instead of becoming tracks. Measured against DCS exports.
WEAPON_TYPE_MARKERS = ("Weapon", "Projectile", "Bomb", "Missile", "Rocket", "Torpedo", "Shrapnel")

#: The four ``T=`` layouts ACMI 2.2 defines, by field count. Three, six and nine fields each name
#: one layout; five is ambiguous, because ``lon|lat|alt|u|v`` (metres) and ``lon|lat|alt|roll|pitch``
#: (degrees) are the same width, and so is every trim of the nine-field form. ``TRANSFORM_LAYOUTS[5]``
#: is the reading used unless the values rule out angles — see ``TrackStore._slots``.
TRANSFORM_LAYOUTS = {
    3: ("lon", "lat", "alt"),
    5: ("lon", "lat", "alt", "u", "v"),
    6: ("lon", "lat", "alt", "roll", "pitch", "yaw"),
    9: ("lon", "lat", "alt", "roll", "pitch", "yaw", "u", "v", "hdg"),
}

#: A five-field line's last two values are angles when they fit roll ``[-180, 180]`` and pitch
#: ``[-90, 90]`` and land further than this from a position the object already has: ``U``/``V`` are
#: metres from the reference point, and an aircraft does not jump 50 km between two frames.
FIVE_FIELD_PLACE_LIMIT = 50_000.0

#: How long a track may keep its position while ``T=`` lines arrive for it before that is reported.
STALL_SECONDS = 30.0


#: What kind of thing a ``Type`` chain describes, in the words the map draws by. The chain's first
#: token is the class ("Air+FixedWing+Wingman+F-16C_50", "Sea+Destroyer+…", "Ground+Vehicle+…");
#: the model name that the map used to classify by is the LAST token, and every object of every
#: class therefore drew the same symbol.
CATEGORY_HEADS = {
    "air": "air",
    "Helicopter": "rotary",
    "Sea": "ship",
    "Naval": "ship",
    "Ship": "ship",
    "Ground": "ground",
    "Land": "ground",
    "Static": "ground",
    "Building": "ground",
}


def category_of(types: str) -> str:
    """The drawing class of one ``Type`` chain: ``air``, ``rotary``, ``ship``, ``ground`` or ``""``.

    A rotary-wing aircraft, a ship and a tank are three different symbols on a controller's map, so
    the class comes from the chain's own words and never from the model name at its end.
    """
    parts = [part.strip() for part in types.split("+") if part.strip()]
    if not parts:
        return ""
    for part in parts[1:3]:
        lowered = part.lower()
        if "rotary" in lowered or "helicopter" in lowered:
            return "rotary"
    head = parts[0]
    return CATEGORY_HEADS.get(head, CATEGORY_HEADS.get(head.lower(), ""))


#: Words that name a class, not a type. An export that shortens a chain to "Air+FixedWing" would
#: otherwise leave "FixedWing" as the model, and the label printed it under every fighter. The ship
#: classes belong here too: a carrier's chain reads "Sea+Watercraft+AircraftCarrier" and its own
#: name is the model.
CLASS_WORDS = frozenset({
    "air", "fixedwing", "fixed", "wing", "rotary", "helicopter", "sea", "ground", "vehicle",
    "weapon", "missile", "bomb", "projectile", "static", "ship", "watercraft", "aircraftcarrier",
    "carrier",
})


def model_of(types: str) -> str:
    """The model a ``Type`` chain names: its last word that is not a class word.

    ``Air+FixedWing+Wingman+F-16C_50`` -> ``F-16C_50``; ``Air+FixedWing`` -> ``""``, because a chain
    with no model in it names nothing a controller can call out — the object's own ``Name`` is the
    model then (see ``Track.kind``).
    """
    parts = [part.strip() for part in types.split("+") if part.strip()]
    for part in reversed(parts):
        if part.lower() not in CLASS_WORDS:
            return part
    return ""


#: The occupant an export invents for an AI unit: ``Pilot-42`` on an aircraft, ``Pilot-10`` on a
#: ship. It is a placeholder, not a callsign, so the group is what a controller reads.
PLACEHOLDER_PILOT = re.compile(r"^pilot(?:[-_ ]?\d+)?$", re.IGNORECASE)


def callsign_of(pilot: str, group: str) -> str:
    """The name a controller calls a track by: the pilot when it is a real name, else the group.

    ``Pilot-42`` names nobody; the flight's group is what a controller can call. A pilot who typed
    their own name is what the map prints, whatever the group is.
    """
    name = (pilot or "").strip()
    if name and not PLACEHOLDER_PILOT.match(name):
        return name
    return (group or "").strip()


#: Below this the object has not moved far enough for its bearing to mean anything, and a symbol
#: jittering on a standstill is worse than one that keeps its last heading.
BEARING_MIN_METRES = 2.0


#: m/s to knots: a controller reads speed in knots, the projection is in metres.
_MS_TO_KT = 1.943844
#: Speed is measured over at least this much sim time. One sample is jitter — an export that puts
#: two updates in one frame, or a frame whose offset moved less than its position did, produced
#: four-figure knots on a 500 kt aircraft.
_SPEED_WINDOW = 1.0
#: Vertical speed is taken over at least this much sim time: altitude is a coarse field and a
#: one-frame difference reads as a climb that never happened.
_CLIMB_WINDOW = 2.0
#: A gap longer than this is a stall, not a measurement: the average across it would be a fiction.
_SPEED_GAP = 12.0
#: The fastest each class is allowed to be, so a bad sample cannot print 3,000 kt.
_SPEED_CEILING = {"air": 1600.0, "rotary": 420.0, "ship": 80.0, "ground": 160.0}


def _motion(track: "Track", offset: float) -> None:
    """Ground speed (kt) and vertical speed (fpm) from the track's own position history.

    The real-time export sends neither speed nor Mach, so both are measured from the positions it
    does send. The history is what makes the number readable: a single pair of samples is one
    frame apart and jittery, so the speed is taken over the oldest sample that is at least
    ``_SPEED_WINDOW`` old, clamped per class, and eased into the last value.
    """
    if track.x is None or track.z is None:
        return
    track.history.append((offset, track.x, track.z, track.alt))
    if len(track.history) < 2:
        return
    oldest = track.history[0]
    for sample in track.history:
        if offset - sample[0] <= _SPEED_GAP and offset - sample[0] >= _SPEED_WINDOW:
            oldest = sample
            break
    seconds = offset - oldest[0]
    if seconds <= 0 or seconds > _SPEED_GAP:
        return
    metres = ((track.x - oldest[1]) ** 2 + (track.z - oldest[2]) ** 2) ** 0.5
    ceiling = _SPEED_CEILING.get(track.category, 2000.0)
    measured = min(metres / seconds * _MS_TO_KT, ceiling)
    track.spd = measured if track.spd is None else track.spd + (measured - track.spd) * 0.6
    # Vertical speed is measured over a longer span than ground speed: altitude arrives coarsely,
    # and a one-frame difference of a metre read as +200 fpm on a level aircraft. A tiny change is
    # level flight, not a climb.
    if track.alt is not None:
        climb = next((sample for sample in track.history
                      if sample[3] is not None and offset - sample[0] >= _CLIMB_WINDOW), None)
        if climb is not None and offset - climb[0] <= _SPEED_GAP:
            span = offset - climb[0]
            feet = (track.alt - climb[3]) * 3.28084
            if abs(feet) < 10.0:
                track.vs = 0
            elif span > 0:
                track.vs = int(round(max(-15000.0, min(15000.0, feet / span * 60.0)) / 50.0) * 50)


def _bearing(was: tuple[float | None, float | None], track: "_Placeable | Any") -> float | None:
    """The heading from *was* to where the track is now, in degrees clockwise from north.

    ``x`` is northing and ``z`` is easting (the projection's own axes), and the map is drawn
    north-up, so a heading is ``atan2(east, north)`` — the same angle the page rotates a symbol by.
    """
    if track.x is None or track.z is None:
        return None
    old_x, old_z = was
    if old_x is None or old_z is None:
        return None
    north = track.x - old_x
    east = track.z - old_z
    if (north * north + east * east) ** 0.5 < BEARING_MIN_METRES:
        return None
    return math.degrees(math.atan2(east, north)) % 360.0


def side_of(color: str | None) -> str:
    """The side a normalised ``Color`` stands for; an unknown colour is ``unknown``, never neutral."""
    return COLOR_SIDES.get(color or "", "unknown")


class _Placeable(Protocol):
    """A stored object that can carry a position: a track or a weapon."""

    x: float | None
    z: float | None
    alt: float | None
    lat: float | None
    lon: float | None


@dataclass(slots=True)
class Track:
    """One object's latest state, with a ring buffer of trail positions beside it."""

    id: int
    x: float | None = None
    z: float | None = None
    alt: float | None = None
    hdg: float | None = None
    #: True when ``hdg`` was flown rather than reported: a derived heading is recomputed on every
    #: move, a reported one is never second-guessed
    hdg_derived: bool = False
    #: ground speed in knots, flown rather than reported: the export carries no speed either
    spd: float | None = None
    fuel: float | None = None
    #: the offset of the last update of any kind, so a silent contact can be named as silent
    seen: float = 0.0
    #: vertical speed in feet per minute, measured from the altitude history
    vs: int | None = None
    #: (offset, x, z, alt) of the recent positions the speed is measured over
    history: deque = field(default_factory=lambda: deque(maxlen=16))
    lat: float | None = None
    lon: float | None = None
    color: str | None = None
    #: the model: the last non-class word of the ``Type`` chain, or the unit's ``Name`` when the
    #: chain names only its class (see ``TrackStore._describe``)
    kind: str = ""
    category: str = ""
    types: str = ""
    #: the unit's type name (``Name`` in the export), never a callsign
    name: str = ""
    group: str = ""
    pilot: str = ""
    trail: deque = field(default_factory=deque)
    last_offset: float = 0.0
    trail_offset: float | None = None

    @property
    def side(self) -> str:
        return side_of(self.color)

    @property
    def callsign(self) -> str:
        """The name a controller calls this track by: the pilot when it is a real name, else the
        group. A track with neither answers nothing."""
        return callsign_of(self.pilot, self.group)


@dataclass(slots=True)
class Weapon:
    """One transient object: position, side, and the frame offset after which it is dropped."""

    id: int
    x: float | None = None
    z: float | None = None
    alt: float | None = None
    lat: float | None = None
    lon: float | None = None
    color: str | None = None
    kind: str = ""
    created: float = 0.0
    expires: float = 0.0

    @property
    def side(self) -> str:
        return side_of(self.color)


@dataclass(slots=True)
class _Hold:
    """One track's static-position window: the offset it opened, the field counts seen in it, and
    whether the stall has already been reported."""

    since: float
    counts: dict[int, int] = field(default_factory=dict)
    logged: bool = False


@dataclass(slots=True)
class Delta:
    """What one frame changed, in the terms the wire frame's ``u``/``g``/``w`` arrays need."""

    epoch: int
    gone: list[int] = field(default_factory=list)
    tracks: list[int] = field(default_factory=list)
    weapons: list[int] = field(default_factory=list)
    reset: bool = False


class TrackStore:
    """The store: load a preamble, then apply frames; nothing here blocks or waits."""

    def __init__(self, header: Header | None = None, *, trail_samples: int = 15,
                 trail_seconds: float = 2.0, weapon_ttl: float = 30.0,
                 weapon_max: int = 2000, track_ttl: float = 0.0,
                 projection: Projection | Mapping[str, Any] | str | None = None) -> None:
        self.epoch = 0
        self.reference: tuple[float, float] = (0.0, 0.0)
        self.tracks: dict[int, Track] = {}
        self.weapons: dict[int, Weapon] = {}
        self.airbases: list[dict] = []
        self.updated = time.monotonic()
        self.last_offset = 0.0
        self.trail_samples = trail_samples
        self.trail_seconds = trail_seconds
        self.weapon_ttl = weapon_ttl
        self.weapon_max = weapon_max
        #: Seconds of stream silence after which a track is dropped. Off by default: the export
        #: re-declares an unchanged object only rarely, so a short TTL would delete aircraft parked
        #: on a ramp. A track that stops moving is drawn dimmed instead (see the page).
        self.track_ttl = track_ttl
        #: the theatre's projection (a ``Projection``, a manifest block or a theatre name), used to
        #: give a line that carries only latitude and longitude a world position; ``None`` leaves
        #: such a line with no ``x``/``z``
        self.projection = projection
        #: field count of the widest ``T=`` line each object has declared
        self._syntax: dict[int, int] = {}
        #: per track, the window in which its position has not changed while lines keep arriving
        self._holds: dict[int, _Hold] = {}
        #: offset of the last frame in which any track's position changed, the offset a still
        #: stream began at, and whether the frame being ingested moved any track
        self._moved_at: float | None = None
        self._still_since: float | None = None
        self._frame_moved = False
        if header is not None:
            self.load(header)

    # ------------------------------------------------------------------ #
    # Lifecycle

    def load(self, header: Header) -> None:
        """Start a new epoch from a preamble: its reference point and the objects it declares."""
        self.epoch += 1
        self._clear()
        self.reference = (float(header.properties.get("ReferenceLatitude", 0.0)),
                          float(header.properties.get("ReferenceLongitude", 0.0)))
        self._ingest(header.objects, 0.0, Delta(self.epoch))
        self._note_stream(0.0)
        self.updated = time.monotonic()

    def set_airbases(self, entries: Iterable[dict]) -> None:
        """Replace the static layer; it belongs to the mission, so a new epoch drops it."""
        self.airbases = list(entries)

    def aerodromes(self) -> list[Track]:
        """The aerodromes the stream declares, each with the elevation its line carried.

        A ground track whose model is ``Aerodrome``: the telemetry's only statement of terrain
        height. One declared without an altitude names no ground height and is left out, so no
        caller can read a missing elevation as sea level.
        """
        return [track for track in self.tracks.values()
                if track.category == "ground" and track.kind == "Aerodrome"
                and track.alt is not None and track.x is not None and track.z is not None]

    def apply(self, frame: Frame, now: float | None = None) -> Delta:
        """Merge one frame and report what changed; an offset that goes backwards starts an epoch."""
        delta = Delta(self.epoch)
        if frame.offset < self.last_offset:
            self.epoch += 1
            self._clear()
            delta = Delta(self.epoch, reset=True)
        self.last_offset = frame.offset
        self._ingest(frame.updates, frame.offset, delta)
        self._note_stream(frame.offset)
        self._expire(frame.offset, delta)
        self._cap(delta)
        self.updated = time.monotonic() if now is None else now
        return delta

    def age(self, now: float | None = None) -> float:
        """Seconds since the last frame, so a caller can report a store as stale without a clock of
        its own."""
        return (time.monotonic() if now is None else now) - self.updated

    def _clear(self) -> None:
        self.tracks.clear()
        self.weapons.clear()
        self.airbases = []
        self._syntax.clear()
        self._holds.clear()
        self._moved_at = None
        self._still_since = None
        self._frame_moved = False

    # ------------------------------------------------------------------ #
    # Ingest

    def _ingest(self, updates: Iterable[ObjectUpdate], offset: float, delta: Delta) -> None:
        for entry in updates:
            if entry.id == 0:
                # object 0 is the file's global property set (ReferenceTime and friends), not an object
                continue
            if entry.deleted:
                self.tracks.pop(entry.id, None)
                self.weapons.pop(entry.id, None)
                self._syntax.pop(entry.id, None)
                self._holds.pop(entry.id, None)
                delta.gone.append(entry.id)
                continue
            properties = entry.properties
            types = properties.get("Type", "")
            # ``Type`` arrives once, at creation: every later line is a bare position update, so an
            # object keeps the class it was stored under. A line with no ``Type`` for an id the store
            # has never seen describes an object it could not draw anyway, and must not become a
            # typeless track — that is what a weapon's position line looks like after its TTL.
            if entry.id in self.weapons:
                self._ingest_weapon(entry, offset, delta)
            elif entry.id in self.tracks:
                self._ingest_track(entry, offset, delta)
            elif types and any(marker in types for marker in WEAPON_TYPE_MARKERS):
                self._ingest_weapon(entry, offset, delta)
            elif types:
                self._ingest_track(entry, offset, delta)

    def _ingest_track(self, entry: ObjectUpdate, offset: float, delta: Delta) -> None:
        properties = entry.properties
        track = self.tracks.get(entry.id)
        if track is None:
            track = Track(id=entry.id, trail=deque(maxlen=self.trail_samples))
            self.tracks[entry.id] = track
        track.seen = offset
        self._describe(track, properties)
        was = (track.x, track.z)
        before = track.hdg
        derived = self._place(track, entry.id, properties.get("T"))
        if (track.x, track.z) != was:
            self._frame_moved = True
        self._watch(track, entry.id, was, offset, properties.get("T"), derived)
        if track.hdg != before:
            track.hdg_derived = False        # the transform carried a heading of its own
        heading = _number(properties["HDG"]) if properties.get("HDG") else None
        if heading is not None:
            track.hdg = heading
            track.hdg_derived = False
        elif track.hdg is None or track.hdg_derived:
            # the telemetry sends no heading on a position line, and a symbol that never turns points
            # north forever: the heading it flew is the bearing from where it was to where it is
            flown = _bearing(was, track)
            if flown is not None:
                track.hdg = flown
                track.hdg_derived = True
        _motion(track, offset)
        track.last_offset = offset
        if track.x is not None and track.z is not None:
            if track.trail_offset is None or offset - track.trail_offset >= self.trail_seconds:
                track.trail.append((track.x, track.z))
                track.trail_offset = offset
        delta.tracks.append(entry.id)

    def _ingest_weapon(self, entry: ObjectUpdate, offset: float, delta: Delta) -> None:
        weapon = self.weapons.get(entry.id)
        if weapon is None:
            weapon = Weapon(id=entry.id, created=offset)
            self.weapons[entry.id] = weapon
        properties = entry.properties
        types = properties.get("Type", "")
        if types:
            weapon.kind = types.rsplit("+", 1)[-1]
        if properties.get("Color"):
            weapon.color = properties["Color"].strip().lower()
        self._place(weapon, entry.id, properties.get("T"))
        weapon.expires = offset + self.weapon_ttl
        delta.weapons.append(entry.id)

    @staticmethod
    def _describe(track: Track, properties: dict[str, str]) -> None:
        types = properties.get("Type", "")
        if types:
            # an export may send a shorter chain later ("Air+FixedWing" after the full one): the
            # most specific chain is the one that names the aircraft
            if not track.types or types.count("+") >= track.types.count("+"):
                track.types = types
            track.category = category_of(types)
        if properties.get("Color"):
            track.color = properties["Color"].strip().lower()
        for source, attribute in (("Name", "name"), ("Group", "group"), ("Pilot", "pilot")):
            if properties.get(source):
                setattr(track, attribute, properties[source])
        if properties.get("FuelWeight"):
            track.fuel = _number(properties["FuelWeight"])
        # the model: the most specific chain's own model wins, and a chain that names only its
        # class leaves the unit's own Name as the only model there is ("Type=Air+FixedWing",
        # "Name=MiG-29 Fulcrum")
        track.kind = model_of(track.types) or track.name

    # ------------------------------------------------------------------ #
    # Position

    def _place(self, item: _Placeable, object_id: int, transform: str | None) -> bool:
        """Merge one ``T=`` line into *item*: only the slots the line fills move.

        A line carrying latitude/longitude and no ``U``/``V`` — a weapon's three-field line, and any
        track exported without world metres — places the object through the projection instead.
        A line that does carry ``U``/``V`` keeps them: a reported world position is never replaced by
        a derived one. Returns whether the position now in the item was derived from the line's
        latitude and longitude.
        """
        if not transform:
            return False
        parts = transform.split("|")
        slots = self._slots(object_id, item, parts)
        positioned = world = False
        for slot, value in zip(slots, parts):
            if not value:
                continue
            number = _number(value)
            if number is None:
                continue
            if slot == "lon":
                item.lon = self.reference[1] + number
                positioned = True
            elif slot == "lat":
                item.lat = self.reference[0] + number
                positioned = True
            elif slot == "alt":
                item.alt = number
            elif slot == "u":
                item.z = number
                world = True
            elif slot == "v":
                item.x = number
                world = True
            elif slot == "hdg" and isinstance(item, Track):
                item.hdg = number
        return self._derive(item) if positioned and not world else False

    def _derive(self, item: _Placeable) -> bool:
        """Set ``x``/``z`` from the item's own latitude and longitude, through the projection.

        Runs on every line that carries a position, so a moving object moves. Without a projection,
        or before both a latitude and a longitude are known, the position is left untouched and the
        answer is ``False``.
        """
        if self.projection is None or item.lat is None or item.lon is None:
            return False
        item.x, item.z = tmerc_forward(item.lat, item.lon, self.projection)
        return True

    def _watch(self, track: Track, object_id: int, was: tuple[float | None, float | None],
               offset: float, transform: str | None, derived: bool) -> None:
        """Report a track whose position stands still for ``STALL_SECONDS`` while lines arrive.

        A position that stops changing while its own ``T=`` lines keep coming means the line is
        being read in a layout whose fourth and fifth slots are not the object's position. One line
        per track per stall, with the field counts that were seen, names the form the export sent.

        A position derived from latitude and longitude is the export's own position, so an object
        that keeps sending the same one is static rather than stalled: it is never reported.

        A stream in which no track moves is a paused mission, not a layout read wrong: nothing is
        reported while the whole stream stands still.
        """
        window = self._holds.get(object_id)
        if derived or track.x is None or track.z is None or (track.x, track.z) != was:
            self._holds.pop(object_id, None)
            return
        if window is None:
            window = _Hold(since=offset)
            self._holds[object_id] = window
        if transform:
            count = transform.count("|") + 1
            window.counts[count] = window.counts.get(count, 0) + 1
        if window.logged or not window.counts or offset - window.since < STALL_SECONDS:
            return
        if self._moved_at is None or self._moved_at < window.since:
            return
        window.logged = True
        log.warning(
            "radar track %d (%s) held its position for %.0f s of stream time while %d T= line(s) "
            "arrived with field counts %s",
            object_id, track.types or "unknown", offset - window.since, sum(window.counts.values()),
            ", ".join(f"{count}:{seen}" for count, seen in sorted(window.counts.items())),
        )

    def _note_stream(self, offset: float) -> None:
        """Record whether any track moved in the frame just ingested, and restart the hold windows
        when a still stream moves again.

        A paused mission keeps sending object lines whose transforms do not change, so no track
        moves while the stream's own offset advances. Any track moving proves the mission runs:
        every open hold window then starts at that frame, so its span counts only the time the
        stream was moving.
        """
        if self._frame_moved:
            if self._still_since is not None:
                for window in self._holds.values():
                    window.since = offset
                self._still_since = None
            self._moved_at = offset
        elif self._still_since is None:
            self._still_since = offset
        self._frame_moved = False

    def _slots(self, object_id: int, item: _Placeable, parts: list[str]) -> tuple[str, ...]:
        """The layout these values are read in: five fields by value, any other width by count.

        A five-field line is ambiguous, and the width of the object's own longest line cannot
        settle it: an aircraft that once sent nine fields sends five when it rolls level, and those
        five are then ``lon|lat|alt|u|v`` with the angles trimmed off the end. Reading them as
        angles leaves the position behind, so the values decide — see ``_angles``.
        """
        count = len(parts)
        known = self._syntax.get(object_id, 0)
        if count in TRANSFORM_LAYOUTS and count > known:
            known = count
            self._syntax[object_id] = count
        if count == 5:
            return TRANSFORM_LAYOUTS[9][:5] if self._angles(parts, item) else TRANSFORM_LAYOUTS[5]
        return TRANSFORM_LAYOUTS.get(known) or TRANSFORM_LAYOUTS[3]

    @staticmethod
    def _angles(parts: list[str], item: _Placeable) -> bool:
        """True when a five-field line's last two values can only be roll and pitch.

        Roll fits ``[-180, 180]`` and pitch ``[-90, 90]``; anything else was metres. Metres are also
        small numbers close to the reference point, so a pair that does fit the angle ranges is
        still metres when reading it that way keeps the object within ``FIVE_FIELD_PLACE_LIMIT``
        of the position it already has. With no position to compare against, the line is read as
        metres: that keeps the object moving, and a frozen symbol is the worse failure.
        """
        roll = _number(parts[3])
        pitch = _number(parts[4])
        if roll is None or pitch is None:
            return False
        if abs(roll) > 180.0 or abs(pitch) > 90.0:
            return False
        if item.x is None or item.z is None:
            return False
        return math.hypot(roll - item.z, pitch - item.x) > FIVE_FIELD_PLACE_LIMIT

    # ------------------------------------------------------------------ #
    # Weapons

    def _expire(self, offset: float, delta: Delta) -> None:
        expired = [object_id for object_id, weapon in self.weapons.items() if weapon.expires <= offset]
        for object_id in expired:
            self._drop(object_id, delta)
        if self.track_ttl <= 0:
            return
        silent = [object_id for object_id, track in self.tracks.items()
                  if offset - track.seen > self.track_ttl]
        for object_id in silent:
            del self.tracks[object_id]
            self._holds.pop(object_id, None)
            delta.gone.append(object_id)

    def _cap(self, delta: Delta) -> None:
        while len(self.weapons) > self.weapon_max:
            oldest = min(self.weapons.items(), key=lambda item: item[1].created)[0]
            self._drop(oldest, delta)

    def _drop(self, object_id: int, delta: Delta) -> None:
        """Forget a weapon and report it gone, so the frame never announces and removes one id."""
        del self.weapons[object_id]
        if object_id in delta.weapons:
            delta.weapons.remove(object_id)
        delta.gone.append(object_id)


def _number(value: str) -> float | None:
    """The value as a float, or ``None`` when the stream carried something that is not a number."""
    try:
        return float(value)
    except ValueError:
        return None
