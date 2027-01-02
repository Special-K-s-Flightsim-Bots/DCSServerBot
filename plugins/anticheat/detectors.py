"""Framework-free detection logic.

Every rule here consumes plain numbers from the mission environment and returns findings.
Nothing in this module knows about Discord, the database or DCS: it is importable and testable
on its own, which is what the detector pins run against.
"""
from __future__ import annotations

import fnmatch
import json
import math
import os
import time

from collections import deque
from dataclasses import dataclass, field
from typing import Iterable

G = 9.81
# A 'Gun' label farther than this multiple of max_range_m is the serializer's missing-weapon
# fallback, not a gun impact.
GUN_FALLBACK_SANITY_FACTOR = 4.0
# Mission time is rounded to milliseconds; this absorbs binary float error at a window boundary.
SPAN_EPSILON_S = 1e-9
# True airspeed no DCS airframe reaches; well below a mach-9 cheat.
ASSUMED_AIRFRAME_SPEED_LIMIT_MS = 1100.0
# Statistical findings of one (player, detector) in a connection session that promote the
# finding to critical; the count clears on disconnect, reconnect and mission load.
REPETITION_ESCALATION = 3

# Tunables that are not part of the per-detector configuration blocks.
SCAN_DEFAULTS = {
    "history_s": 90.0,
    # Airborne sample time a constant-fuel window must contain; an all-ground window is a
    # parked or taxiing aircraft, never a flatline. A shorter configured window needs all of it.
    "flatline_airborne_s": 15.0,
    "flatline_epsilon": 1e-6,
    "flatline_floor": 0.05,
    # Seconds after an empty (at or below ``flatline_floor``) fuel reading during which
    # credible readings re-baseline freely: a spawn, air start or a bot restart can report 0
    # or a partial level before the true fuel state arrives.
    "fuel_settle_s": 2.0,
    # Total airborne path a constant-fuel window must cover; a frozen ghost can jitter a metre
    # or two as its client stalls, while any flown aircraft covers hundreds of metres or more.
    "flatline_motion_m": 50.0,
    # Long-window no-burn rule: a flying aircraft with its engine running loses far more than
    # this fraction of capacity over the window, so a level held by micro top-ups (a sawtooth
    # inside the gauge-noise floor) is a finding. The window is longer than ``history_s`` on
    # purpose, so the rule keeps its own fuel history in the track.
    "fuel_burn_window_s": 300.0,
    "fuel_burn_floor": 0.005,
    "g_min_speed": 60.0,
    "displacement_min_dt": 0.05,
    "displacement_slack_m": 25.0,
}

# Per-detector blocks. Every key is optional in the plugin config; a missing key keeps the
# default here. ``enabled`` defaults to true, ``alert`` to true except for the statistical
# fuel_flatline, immortal and allowed_weapons detectors. ``screenshot`` defaults to evidence
# for fuel, fuel_flatline, envelope, immortal, allowed_weapons and unlimited_weapons and to
# none for every other detector; injected_spawn has no screenshot key.
DETECTOR_DEFAULTS: dict[str, dict] = {
    "fuel": {
        "enabled": True,
        "alert": True,
        "screenshot": "evidence",
        "cooldown_s": 30.0,
        # A rise at or below this fraction of capacity is gauge quantisation noise, above the
        # fuel gauge's own resolution but below any real fuel addition.
        "gauge_floor": 0.01,
        "give_up_s": 8.0,
    },
    "fuel_flatline": {
        "enabled": True,
        "alert": False,
        "screenshot": "evidence",
        "cooldown_s": 30.0,
        "window_s": 60.0,
    },
    "envelope": {
        "enabled": True,
        "alert": True,
        "screenshot": "evidence",
        "cooldown_s": 30.0,
        "g_limit_default": 9.0,
        "g_margin": 1.25,
        "window_s": 3.0,
        "max_speed_ms": ASSUMED_AIRFRAME_SPEED_LIMIT_MS,
        "speed_margin": 1.25,
        "dive_descent_ms": 20.0,
        "gross_speed_factor": 1.6,
    },
    "displacement": {
        "enabled": True,
        "alert": True,
        "screenshot": "none",
        "cooldown_s": 30.0,
        "margin": 1.4,
        "max_gap_s": 5.0,
    },
    "gun_range": {
        "enabled": True,
        "alert": True,
        "screenshot": "none",
        "cooldown_s": 30.0,
        "max_range_m": 10000.0,
    },
    "hit_without_shot": {
        "enabled": True,
        "alert": True,
        "screenshot": "none",
        "cooldown_s": 30.0,
        "restart_grace_s": 180.0,
    },
    "injected_spawn": {
        "enabled": True,
        "alert": True,
        "window_s": 10.0,
        "min_events": 5,
        "cooldown_s": 120.0,
    },
    "unlimited_weapons": {
        "enabled": True,
        "alert": True,
        "screenshot": "evidence",
        "cooldown_s": 30.0,
        "warmup_s": 10.0,
    },
    "immortal": {
        "enabled": True,
        "alert": False,
        "screenshot": "evidence",
        "cooldown_s": 30.0,
        "min_damage": 0.01,
        "min_hits": 1,
        "window_s": 120.0,
        "settle_s": 3.0,
    },
    "allowed_weapons": {
        "enabled": True,
        "alert": False,
        "screenshot": "evidence",
        "cooldown_s": 30.0,
        "exemptions": {},
        "data_file": "",
    },
}

DEFAULT_ALLOWLIST_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "allowed_weapons.json")
# A malformed or hostile data file cannot exhaust memory or parse for minutes.
MAX_ALLOWLIST_BYTES = 4 * 1024 * 1024

SCREENSHOT_MODES = ("none", "evidence", "alert", "both")
# DCS Group.Category values of aircraft units; every other category (ground, ship, train) is a
# Combined Arms vehicle and sits outside the unlimited-weapons check.
AIRCRAFT_UNIT_CATEGORIES = frozenset({0, 1})


def detector_settings(detectors: dict | None, name: str) -> dict:
    """Return the merged settings of one detector block: built-in default plus config.

    An unknown ``screenshot`` value is silently treated as ``none``. ``injected_spawn`` has no
    ``screenshot`` key, and any configured one is dropped.
    """
    defaults = DETECTOR_DEFAULTS.get(name)
    configured = (detectors or {}).get(name) or {}
    if defaults is None:
        return dict(configured)
    merged = {**defaults, **configured}
    if name == "injected_spawn":
        merged.pop("screenshot", None)
        return merged
    if merged.get("screenshot") not in SCREENSHOT_MODES:
        merged["screenshot"] = "none"
    return merged


@dataclass(slots=True)
class Frame:
    """One sampled player aircraft.

    ``t`` is mission time in seconds. ``pos`` and ``vel`` are DCS world vectors (x north,
    y up, z east), metres and metres per second.
    """
    t: float
    name: str
    type: str
    fuel: float          # 0..1 of internal fuel
    life: float          # absolute hit points as DCS reports them (unit:getLife())
    pos: tuple[float, float, float]
    vel: tuple[float, float, float]
    uid: int = 0             # unit id: changes on respawn, slot change or air-start
    in_air: bool = True      # False while parked, taxiing or on the runway
    on_tanker: bool = False  # within 100 m of a unit carrying the Tankers attribute
    life0: float = 0.0       # initial hit points of the aircraft type (unit:getLife0())

    @property
    def speed(self) -> float:
        return math.sqrt(self.vel[0] ** 2 + self.vel[1] ** 2 + self.vel[2] ** 2)


def damage_fraction(frame: Frame) -> float | None:
    """Damage meter reading of one frame: 1 - life / life0, or None when life0 is unusable."""
    life0 = frame.life0
    if isinstance(life0, bool) or not isinstance(life0, (int, float)) or life0 <= 0:
        return None
    return 1.0 - frame.life / life0


@dataclass(slots=True)
class _ImmortalHit:
    """One landed hit waiting for its damage rise to settle."""
    t: float
    pre_damage: float
    weapon: str = ""
    peak: float | None = None
    damage_gain: float = 0.0


def json_safe(value):
    """Return a plain JSON-serialisable copy of ``value``.

    Dict keys become strings, tuples and sets become lists and any other object becomes its
    string form, so an evidence payload never carries a Lua table or an unserialisable value.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [json_safe(item) for item in sorted(value, key=str)]
    return str(value)


@dataclass(slots=True)
class Finding:
    detector: str
    severity: str           # critical | statistical
    detail: str
    measured: dict = field(default_factory=dict)
    expected: dict = field(default_factory=dict)


def _angle_between(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    na = math.sqrt(a[0] ** 2 + a[1] ** 2 + a[2] ** 2)
    nb = math.sqrt(b[0] ** 2 + b[1] ** 2 + b[2] ** 2)
    if na < 1e-6 or nb < 1e-6:
        return 0.0
    dot = (a[0] * b[0] + a[1] * b[1] + a[2] * b[2]) / (na * nb)
    return math.acos(max(-1.0, min(1.0, dot)))


def load_factor(frame: Frame, previous: Frame) -> float | None:
    """Load factor implied by the turn between two frames, in g.

    Returns ``None`` when the sample pair cannot carry the measurement: no time passed, the
    mission clock went backwards, or the aircraft was too slow for a turn rate to mean anything.
    """
    dt = frame.t - previous.t
    if dt <= 0:
        return None
    speed = (frame.speed + previous.speed) / 2
    if speed < SCAN_DEFAULTS["g_min_speed"]:
        return None
    omega = _angle_between(previous.vel, frame.vel) / dt
    return speed * omega / G


class PlayerTrack:
    """Rolling history for one player in one mission."""

    def __init__(self, detectors: dict | None = None):
        self.blocks = {name: detector_settings(detectors, name) for name in DETECTOR_DEFAULTS}
        self.frames: deque[Frame] = deque(maxlen=2000)
        # Long-window fuel history: (t, fuel, in_air, on_tanker, pos) per sample, kept for
        # ``fuel_burn_window_s`` so the no-burn rule outlives the shorter frame window.
        self._fuel_history: deque[tuple[float, float, bool, bool,
                                        tuple[float, float, float]]] = deque()
        self._fuel_refuel_last: float | None = None
        self._fuel_uid: int | None = None
        self._fuel_min: float | None = None
        self._fuel_rise_since: float | None = None
        self._fuel_settle_until: float | None = None
        self._immortal_pending: list[_ImmortalHit] = []
        self._immortal_zero: deque[_ImmortalHit] = deque()

    def reset(self) -> None:
        self.frames.clear()
        self._fuel_history.clear()
        self._fuel_refuel_last = None
        self._fuel_reset()
        self._immortal_reset()

    def _immortal_reset(self) -> None:
        """Forget every pending and counted hit: only a new aircraft does this."""
        self._immortal_pending.clear()
        self._immortal_zero.clear()

    def _fuel_reset(self) -> None:
        """Forget the fuel baseline: only a legal fuel rise or a new aircraft does this."""
        self._fuel_uid = None
        self._fuel_min = None
        self._fuel_rise_since = None
        self._fuel_settle_until = None

    def fuel_refuel(self, t: float | None = None) -> None:
        """Re-baseline fuel after a refuelling event: the level may legally rise from *t* on.

        With a mission time the following ``fuel_settle_s`` is a settle window, so rows of a
        frame batch sampled before the event cannot anchor the baseline against the new level.
        """
        self._fuel_min = None
        self._fuel_rise_since = None
        if t is None:
            self._fuel_settle_until = None
            return
        self._fuel_refuel_last = t
        until = t + SCAN_DEFAULTS["fuel_settle_s"]
        if self._fuel_settle_until is None or until > self._fuel_settle_until:
            self._fuel_settle_until = until

    def _trim(self) -> None:
        if not self.frames:
            return
        horizon = self.frames[-1].t - SCAN_DEFAULTS["history_s"]
        while self.frames and self.frames[0].t < horizon:
            self.frames.popleft()

    def _discontinuous(self, previous: Frame, frame: Frame) -> bool:
        """True when this sample cannot be compared with the previous one as one flight.

        ``life`` is absolute hit points (``unit:getLife()``). A rise of more than 1.0 is a
        repair or a new airframe. A sampling gap, a type change or a life rise breaks the
        continuity; death and re-slot are handled by the lifecycle event reset instead.
        """
        block = self.blocks["displacement"]
        if frame.t - previous.t > block["max_gap_s"]:
            # the aircraft was not observed: a sampling gap is never a displacement
            return True
        if frame.type != previous.type:
            # another aircraft type on the same player name
            return True
        return frame.life - previous.life > 1.0

    def feed(self, frame: Frame, limits: dict | None = None) -> list[Finding]:
        if self.frames:
            previous = self.frames[-1]
            if frame.t < previous.t:
                # mission clock went backwards: a new mission, a reload or a slot change
                self.reset()
            elif frame.uid != previous.uid:
                # a new unit id is another aircraft (respawn, slot change, air-start)
                self.frames.clear()
                self._fuel_history.clear()
                self._fuel_refuel_last = None
                self._fuel_reset()
                self._immortal_reset()
            elif self._discontinuous(previous, frame):
                # a gap, a type change or a restored life is not a continuous flight
                self.reset()
        self._fuel_history.append((frame.t, frame.fuel, frame.in_air,
                                   frame.on_tanker, frame.pos))
        horizon = frame.t - SCAN_DEFAULTS["fuel_burn_window_s"] - 1.0
        while self._fuel_history and self._fuel_history[0][0] < horizon:
            self._fuel_history.popleft()
        findings: list[Finding] = []
        findings.extend(self._check_fuel(frame))
        findings.extend(self._check_displacement(frame))
        self.frames.append(frame)
        findings.extend(self._check_envelope(frame, limits))
        findings.extend(self._check_immortal(frame))
        self._trim()
        return findings

    def record_hit(self, t: float, uid: int, shooter: str, weapon: str) -> None:
        """Remember one landed hit on a tracked player aircraft at mission time *t*.

        A hit is measured only against a sampled aircraft of the same unit id that is in the
        air, has a usable initial hit-point value and was not fired by the player who flies it.
        """
        block = self.blocks["immortal"]
        if not block["enabled"] or not self.frames:
            return
        frame = self.frames[-1]
        if frame.uid != uid or not frame.in_air:
            return
        if shooter and shooter == frame.name:
            return
        damage = damage_fraction(frame)
        if damage is None:
            return
        if self._immortal_pending and t < self._immortal_pending[-1].t:
            self._immortal_pending.clear()
        if self._immortal_zero and t < self._immortal_zero[-1].t:
            self._immortal_zero.clear()
        self._immortal_pending.append(_ImmortalHit(t=t, pre_damage=damage, weapon=weapon or ""))

    def _check_immortal(self, frame: Frame) -> list[Finding]:
        """Settle pending hits against the following samples and count those that did nothing.

        A hit settles once a sample at least ``settle_s`` after it has landed; the highest
        damage fraction in between is the damage the hit caused. A hit whose damage rise is
        below ``min_damage`` is counted, and ``min_hits`` counted hits inside ``window_s``
        raise one statistical finding. Counted hits are consumed by that finding, so the
        repetition escalation needs a fresh set of hits for the next one.
        """
        block = self.blocks["immortal"]
        if not block["enabled"]:
            return []
        damage = damage_fraction(frame)
        if damage is None:
            self._immortal_pending.clear()
            return []
        settle_s = float(block["settle_s"])
        min_damage = float(block["min_damage"])
        remaining: list[_ImmortalHit] = []
        for hit in self._immortal_pending:
            if frame.t <= hit.t:
                remaining.append(hit)
                continue
            if hit.peak is None or damage > hit.peak:
                hit.peak = damage
            if frame.t - hit.t < settle_s - SPAN_EPSILON_S:
                remaining.append(hit)
                continue
            hit.damage_gain = hit.peak - hit.pre_damage
            if hit.damage_gain < min_damage:
                self._immortal_zero.append(hit)
        self._immortal_pending = remaining
        window = float(block["window_s"])
        horizon = frame.t - window
        while self._immortal_zero and self._immortal_zero[0].t < horizon:
            self._immortal_zero.popleft()
        min_hits = int(block["min_hits"])
        if len(self._immortal_zero) < min_hits:
            return []
        hits = list(self._immortal_zero)
        self._immortal_zero.clear()
        weapons = sorted({hit.weapon for hit in hits if hit.weapon})
        return [Finding(
            detector="immortal",
            severity="statistical",
            detail=(f"{len(hits)} hit{'s' if len(hits) != 1 else ''} in {window:.0f} s "
                    f"raised the damage meter by less than {min_damage:.0%}"),
            measured={"hits": len(hits), "window_s": window,
                      "damage_gains": [round(hit.damage_gain, 4) for hit in hits],
                      "weapons": weapons, "uid": frame.uid, "type": frame.type},
            expected={"min_hits": min_hits, "min_damage": min_damage},
        )]

    # -- D-01 -------------------------------------------------------------------------------
    def _check_fuel(self, frame: Frame) -> list[Finding]:
        """Fuel may never rise in the air unless a tanker or a new aircraft explains it.

        The baseline is the lowest fuel seen since the last re-baseline, so a slow gain is
        caught as surely as a step. A rise at or below ``gauge_floor`` is gauge quantisation
        noise and never flags; the baseline stays the minimum, so successive small increments
        add up until the total rise exceeds the floor. A rise that falls back within
        ``fuel_give_up_s`` is a gauge or script glitch and is dropped, the same way missionstats
        rejects a one-off spawn jump. Grounded samples and tanker contact re-baseline instead of comparing:
        both are legal places for fuel to increase. A reading at or below the glide floor
        (``flatline_floor``) is empty or not yet initialised (spawn, air start, bot restart,
        loadout not applied) and is never a baseline for a rise: the detector waits for the
        first credible level, and a later empty sample never lowers an existing baseline.
        An empty reading starts a short settle (``fuel_settle_s``) in which credible levels
        re-baseline freely, so a partial first reading after a restart cannot anchor a rise.
        """
        block = self.blocks["fuel"]
        if not block["enabled"]:
            return []
        if not frame.in_air or frame.on_tanker:
            self._fuel_reset()
            return []
        floor = SCAN_DEFAULTS["flatline_floor"]
        if self._fuel_uid != frame.uid:
            self._fuel_uid = frame.uid
            self._fuel_min = None
            self._fuel_rise_since = None
            self._fuel_settle_until = None
        settle_until = self._fuel_settle_until
        if settle_until is not None and frame.t < settle_until:
            # post-empty settle: credible levels re-baseline freely, no rise is armed yet
            if frame.fuel > floor:
                self._fuel_min = frame.fuel
            self._fuel_rise_since = None
            return []
        self._fuel_settle_until = None
        baseline = self._fuel_min
        if baseline is None:
            self._fuel_rise_since = None
            if frame.fuel <= floor:
                self._fuel_settle_until = frame.t + SCAN_DEFAULTS["fuel_settle_s"]
            else:
                self._fuel_min = frame.fuel
            return []
        if frame.fuel <= floor:
            # an empty reading is not a credible level and never lowers the baseline
            self._fuel_rise_since = None
            return []
        if frame.fuel < baseline:
            self._fuel_min, self._fuel_rise_since = frame.fuel, None
            return []
        rise = frame.fuel - baseline
        if rise <= block["gauge_floor"]:
            self._fuel_rise_since = None
            return []
        if self._fuel_rise_since is None:
            self._fuel_rise_since = frame.t
            return []
        if frame.t - self._fuel_rise_since < block["give_up_s"]:
            return []
        finding = Finding(
            detector="fuel",
            severity="critical",
            detail=f"fuel rose by {rise:.4f} of capacity in the air with no tanker contact",
            measured={"fuel": round(frame.fuel, 4), "baseline": round(baseline, 4),
                      "rise": round(rise, 4), "type": frame.type},
            expected={"max_rise": block["gauge_floor"],
                      "allowed": "ground refuelling, tanker contact or a new aircraft"},
        )
        self._fuel_min, self._fuel_rise_since = frame.fuel, None
        return [finding]

    # -- D-03 -------------------------------------------------------------------------------
    def _check_displacement(self, frame: Frame) -> list[Finding]:
        """Position jumps between consecutive samples, airborne only: both frames must fly."""
        block = self.blocks["displacement"]
        if not block["enabled"]:
            return []
        previous = self.frames[-1] if self.frames else None
        if previous is None:
            return []
        if not frame.in_air or not previous.in_air:
            # ground movement (taxi, trailing, apron, carrier deck) is never a displacement
            return []
        dt = frame.t - previous.t
        if dt < SCAN_DEFAULTS["displacement_min_dt"]:
            return []
        moved = math.dist(frame.pos, previous.pos)
        plausible = ((frame.speed + previous.speed) / 2) * dt + SCAN_DEFAULTS["displacement_slack_m"]
        if moved <= plausible * block["margin"]:
            return []
        return [Finding(
            detector="displacement",
            severity="critical",
            detail=f"moved {moved:.0f} m in {dt:.2f} s at {frame.speed:.0f} m/s",
            measured={"moved_m": round(moved, 1), "dt_s": round(dt, 3),
                      "speed_ms": round(frame.speed, 1), "uid": frame.uid,
                      "type": frame.type, "prev_speed_ms": round(previous.speed, 1)},
            expected={"plausible_m": round(plausible, 1),
                      "margin": block["margin"]},
        )]

    # -- D-02 -------------------------------------------------------------------------------
    @staticmethod
    def _numeric_limit(limits: dict | None, key: str) -> float | None:
        """A positive numeric descriptor value, or None when absent or unusable."""
        if not isinstance(limits, dict):
            return None
        value = limits.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value) if value > 0 else None

    def _check_envelope(self, frame: Frame, limits: dict | None = None) -> list[Finding]:
        """Check the G rule and the airspeed rule over the recent window.

        The speed rule counts only in-air samples at or above the limit ``max(speedMax...) *
        speed_margin`` whose vertical speed is no steeper than ``dive_descent_ms``: a steep dive
        is gravity, not airframe or engine, and DCS ``speedMax`` is the level top speed.
        ``dive_descent_ms`` of 0 disables that exemption. A sample above ``base_limit *
        gross_speed_factor`` counts regardless of vertical speed: gross is 1.6x the airframe
        limit, above any drag-limited dive and below a mach-9 cheat. A speed finding whose peak
        exceeds the gross speed is critical immediately; a lower peak is statistical and
        ``_escalate`` promotes it on repetition in the connection session.
        """
        block = self.blocks["envelope"]
        if not block["enabled"]:
            return []
        # self.frames already holds ``frame``: the caller appends before calling this.
        window = block["window_s"]
        recent = [f for f in self.frames if f.t >= frame.t - window]
        findings: list[Finding] = []
        factors: list[float] = []
        for earlier, later in zip(recent, recent[1:]):
            value = load_factor(later, earlier)
            if value is not None:
                factors.append(value)
        if len(factors) >= 3:
            airframe_g = self._numeric_limit(limits, "NyMax")
            if airframe_g is not None:
                limit_g = airframe_g
                limit_source = "airframe"
            else:
                limit_g = float(block["g_limit_default"])
                limit_source = "default"
            limit = limit_g * block["g_margin"]
            over = [value for value in factors if value > limit]
            if len(over) >= 3:
                peak = max(over)
                findings.append(Finding(
                    detector="envelope",
                    severity="critical",
                    detail=f"peak {peak:.1f} g implied by turn rate, {len(over)} samples over "
                           f"{limit:.1f} g in {window:.0f} s ({limit_source} limit)",
                    measured={"load_factor_g": round(peak, 2), "samples_over_limit": len(over),
                              "samples": len(factors), "speed_ms": round(frame.speed, 1),
                              "type": frame.type},
                    expected={"limit_g": round(limit, 2),
                              "limit_source": limit_source,
                              "airframe_limit_g": airframe_g,
                              "assumed_airframe_limit_g": block["g_limit_default"]},
                ))
        speed_values = [value for value in (self._numeric_limit(limits, key)
                                            for key in ("speedMax", "speedMax0", "speedMax10K"))
                        if value is not None]
        if speed_values:
            airframe_speed = max(speed_values)
            base_speed = airframe_speed
            max_speed = airframe_speed * float(block["speed_margin"])
            speed_source = "airframe"
        else:
            airframe_speed = None
            base_speed = float(block["max_speed_ms"])
            max_speed = base_speed
            speed_source = "default"
        dive_descent = float(block.get("dive_descent_ms", 20.0))
        gross_factor = float(block.get("gross_speed_factor", 1.6))
        gross_speed = base_speed * gross_factor
        if max_speed > 0 and frame.in_air:
            airborne = [f for f in recent if f.in_air]
            if dive_descent > 0:
                counting = [f for f in airborne
                            if f.vel[1] >= -dive_descent or f.speed > gross_speed]
            else:
                counting = airborne
            over_speed = [f for f in counting if f.speed > max_speed]
            if len(over_speed) >= 3:
                peak_speed = max(f.speed for f in over_speed)
                gross = peak_speed > gross_speed
                detail = (f"speed {peak_speed:.1f} m/s above the {max_speed:.1f} m/s envelope "
                          f"limit, {len(over_speed)} samples in {window:.0f} s ({speed_source} "
                          f"limit)")
                if not gross:
                    detail += " (marginal)"
                findings.append(Finding(
                    detector="envelope",
                    severity="critical" if gross else "statistical",
                    detail=detail,
                    measured={"speed_ms": round(peak_speed, 1),
                              "samples_over_limit": len(over_speed),
                              "samples": len(airborne),
                              "dive_exempt_samples": len(airborne) - len(counting),
                              "type": frame.type},
                    expected={"max_speed_ms": max_speed,
                              "limit_source": speed_source,
                              "airframe_limit_ms": airframe_speed,
                              "speed_margin": block["speed_margin"],
                              "dive_descent_ms": dive_descent,
                              "gross_speed_ms": round(gross_speed, 1),
                              "gross_speed_factor": gross_factor,
                              "assumed_airframe_limit_ms": ASSUMED_AIRFRAME_SPEED_LIMIT_MS},
                ))
        return findings


class DetectorSet:
    """One instance of the detector state for one server, cleared per mission."""

    def __init__(self, detectors: dict | None = None):
        self.config = detectors or {}
        self.tracks: dict[str, PlayerTrack] = {}
        self._last_finding: dict[tuple[str, str], float] = {}
        self._statistical: dict[tuple[str, str], int] = {}
        # unit id -> engine-out spans (shutdown mission time, startup mission time or None
        # while the engines are still out)
        self._engine_glide: dict[int, list[tuple[float, float | None]]] = {}
        # player name -> mission time of the latest refuelling event not yet seen by a frame
        self._fuel_refuel_at: dict[str, float] = {}

    def settings(self, name: str) -> dict:
        return detector_settings(self.config, name)

    def enabled(self, name: str) -> bool:
        return bool(self.settings(name)["enabled"])

    def alert(self, name: str) -> bool:
        return bool(self.settings(name).get("alert", True))

    def reset(self) -> None:
        self.tracks.clear()
        self._last_finding.clear()
        self._statistical.clear()
        self._engine_glide.clear()
        self._fuel_refuel_at.clear()

    def reset_player(self, name: str) -> None:
        """Forget one player's track: the next frame starts a fresh flight.

        A respawn resets the track only; the connection-session statistical count survives.
        """
        self._fuel_refuel_at.pop(name, None)
        track = self.tracks.pop(name, None)
        if track is not None:
            if track.frames:
                self.clear_engine(track.frames[-1].uid)
            track.reset()

    def refuel_player(self, name: str, t: float | None = None) -> None:
        """Record a refuelling event for one player: the fuel level may legally rise from *t* on.

        The settle window is kept per player until a frame inside it is fed, so a batch sampled
        just before the event cannot anchor the old level after a track was just created.
        """
        track = self.tracks.get(name)
        if t is None:
            if track is not None:
                track.fuel_refuel(None)
            self._fuel_refuel_at.pop(name, None)
            return
        previous = self._fuel_refuel_at.get(name)
        if previous is None or t > previous:
            self._fuel_refuel_at[name] = t
        if track is not None:
            track.fuel_refuel(t)

    def _latest_uid_time(self, uid: int) -> float:
        """Latest sampled mission time of *uid*, or 0.0 when no track holds that aircraft."""
        latest = 0.0
        for track in self.tracks.values():
            if track.frames and track.frames[-1].uid == uid:
                latest = max(latest, track.frames[-1].t)
        return latest

    def engine_shutdown(self, uid: int, t: float | None = None) -> None:
        """Mark one unit id engine-out from mission time *t* until an engine startup.

        Multi-engine simplification: one shutdown marks the aircraft engine-out, so a second
        shutdown of the same unit while it is already out is folded into the open span; any
        startup of that unit closes the span again. A missing *t* falls back to the latest
        sampled mission time of the unit.
        """
        if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
            return
        spans = self._engine_glide.setdefault(uid, [])
        if spans and spans[-1][1] is None:
            return
        started = self._latest_uid_time(uid) if t is None else float(t)
        spans.append((started, None))

    def engine_startup(self, uid: int, t: float | None = None) -> None:
        """Clear engine-out for one unit id: any startup of the aircraft ends its glide."""
        if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
            return
        spans = self._engine_glide.get(uid)
        if not spans or spans[-1][1] is not None:
            return
        started, _ = spans[-1]
        ended = self._latest_uid_time(uid) if t is None else float(t)
        spans[-1] = (started, max(started, ended))

    def clear_engine(self, uid: int) -> None:
        """Drop every engine-out span of one unit id."""
        self._engine_glide.pop(uid, None)

    def player_for_uid(self, uid: int) -> str | None:
        """Player name whose latest sampled aircraft carries unit id *uid*, or None."""
        if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
            return None
        for name, track in self.tracks.items():
            if track.frames and track.frames[-1].uid == uid:
                return name
        return None

    def record_hit(self, t: float, uid: int, shooter: str, weapon: str) -> bool:
        """Route one landed hit to the tracked player aircraft with unit id *uid*."""
        name = self.player_for_uid(uid)
        if name is None:
            return False
        self.tracks[name].record_hit(t, uid, shooter, weapon)
        return True

    def clear_session(self, name: str | None = None) -> None:
        """Forget statistical finding counts for one connection session, or all players."""
        if name is None:
            self._statistical.clear()
            return
        for key in [key for key in self._statistical if key[0] == name]:
            del self._statistical[key]

    def _escalate(self, player: str, finding: Finding) -> Finding:
        """Count a statistical finding per (player, detector); the third raises it as critical."""
        if finding.severity != "statistical":
            return finding
        key = (player, finding.detector)
        count = self._statistical.get(key, 0) + 1
        self._statistical[key] = count
        if count >= REPETITION_ESCALATION:
            finding.severity = "critical"
            finding.detail = (f"repeated {REPETITION_ESCALATION}x in this session: "
                              f"{finding.detail}")
        return finding

    def _cooled(self, player: str, finding: Finding, t: float) -> bool:
        """True when the finding is outside this player's cooldown for the detector."""
        cooldown = float(self.settings(finding.detector).get("cooldown_s", 30.0))
        key = (player, finding.detector)
        last = self._last_finding.get(key)
        if last is not None and last <= t and t - last < cooldown:
            return False
        self._last_finding[key] = t
        return True

    def feed(self, frames: Iterable[Frame],
             limits: dict[str, dict] | None = None) -> list[tuple[str, Finding]]:
        findings: list[tuple[str, Finding]] = []
        for frame in frames:
            track = self.tracks.get(frame.name)
            if track is None:
                track = self.tracks[frame.name] = PlayerTrack(self.config)
            if track.frames:
                previous = track.frames[-1]
                if frame.t < previous.t:
                    # mission clock went backwards: a new mission, a reload or a slot change
                    self._engine_glide.clear()
                elif frame.uid != previous.uid:
                    # a new unit id is another aircraft (respawn, slot change, air-start)
                    self.clear_engine(previous.uid)
                    self.clear_engine(frame.uid)
            mark = self._fuel_refuel_at.get(frame.name)
            if mark is not None:
                if frame.t <= mark + SCAN_DEFAULTS["fuel_settle_s"]:
                    track.fuel_refuel(mark)
                else:
                    del self._fuel_refuel_at[frame.name]
            frame_limits = limits.get(frame.type) if limits else None
            for finding in track.feed(frame, frame_limits):
                if self._cooled(frame.name, finding, frame.t):
                    findings.append((frame.name, self._escalate(frame.name, finding)))
        return findings

    # -- D-01 (flatline half) ---------------------------------------------------------------
    def flatlines(self) -> list[tuple[str, Finding]]:
        """Fuel that never moves while the aircraft is flying, reported by the caller on a tick.

        The observed span must cover the window: a track with less history (fresh track, recent
        reset or connect) is skipped, never flagged. A reading at or below ``flatline_floor`` is
        legal and never a flatline: an empty tank and the residual fuel of flamed-out engines both
        glide without burning.

        The speed of the aircraft is not part of the rule: a flying helicopter and a hover are
        evaluated like a fixed-wing aircraft. The finding needs an airborne last sample and at
        least ``flatline_airborne_s`` seconds of airborne samples inside the window, so a
        parked, taxiing or shut-down aircraft never flags. A landing does not break the evidence
        by itself: the fuel must stay identical through the ground stop too, so a ground refuel
        that changes the level breaks the window while a constant level carries across it. The
        aircraft must also move over the airborne window: a unit frozen in place has lost its
        client (a ghost the server still lists) and is skipped, while a flying or hovering
        helicopter burns fuel and cannot hold a constant level anyway.

        Engine-out samples glide on residual fuel without burning it: a unit whose engines are
        still out (no startup event yet) is skipped, and a window whose span overlaps any
        engine-out span is skipped too, so after a relight a fresh full window is required.
        """
        block = self.settings("fuel_flatline")
        if not block["enabled"]:
            return []
        result: list[tuple[str, Finding]] = []
        window = float(block["window_s"])
        min_airborne = min(window, SCAN_DEFAULTS["flatline_airborne_s"])
        for name, track in self.tracks.items():
            if not track.frames:
                continue
            if not track.frames[-1].in_air:
                # a grounded last sample is never a finding: refuelling on the ground is legal
                continue
            fence = track.frames[-1].t - window - SPAN_EPSILON_S
            frames = [f for f in track.frames if f.t >= fence]
            if len(frames) < 5:
                continue
            if frames[-1].t - frames[0].t < window - SPAN_EPSILON_S:
                # less than a full window of history: a short track cannot be a flatline
                continue
            spans = self._engine_glide.get(track.frames[-1].uid)
            if spans and any(
                    startup is None
                    or (shutdown <= frames[-1].t and startup >= frames[0].t)
                    for shutdown, startup in spans):
                # engine-out glide: skipped while out, and a fresh window is required after a
                # relight because the window must not span the glide
                continue
            airborne_s = sum(b.t - a.t for a, b in zip(frames, frames[1:])
                             if a.in_air and b.in_air)
            if airborne_s < min_airborne - SPAN_EPSILON_S:
                continue
            path_m = sum(math.dist(a.pos, b.pos) for a, b in zip(frames, frames[1:])
                         if a.in_air and b.in_air)
            if path_m < SCAN_DEFAULTS["flatline_motion_m"]:
                # the aircraft never moved: a frozen unit with no client behind it, not a flight
                continue
            fuels = [f.fuel for f in frames]
            if max(fuels) - min(fuels) > SCAN_DEFAULTS["flatline_epsilon"]:
                continue
            if max(fuels) <= SCAN_DEFAULTS["flatline_floor"]:
                # an empty tank or flamed-out engines gliding on residual fuel are legal
                continue
            finding = Finding(
                detector="fuel_flatline",
                severity="statistical",
                detail=f"fuel constant at {fuels[0]:.4f} over {window:.0f} s while flying",
                measured={"fuel": round(fuels[0], 4), "samples": len(frames),
                          "airborne_s": round(airborne_s, 1), "path_m": round(path_m, 1),
                          "type": frames[-1].type, "engine_out": False},
                expected={"max_delta": SCAN_DEFAULTS["flatline_epsilon"],
                          "min_airborne_s": min_airborne},
            )
            if self._cooled(name, finding, frames[-1].t):
                result.append((name, self._escalate(name, finding)))
        for name, track in self.tracks.items():
            finding = self._fuel_noburn(name, track)
            if finding is not None:
                result.append((name, finding))
        return result

    def _fuel_noburn(self, name: str, track: "PlayerTrack") -> Finding | None:
        """Long-window fuel rule: flying with the engine running, fuel has to decrease.

        Over ``fuel_burn_window_s`` the largest decrease from the running peak of the level must
        reach ``fuel_burn_floor`` of capacity. A level held constant by sub-floor top-ups (a
        sawtooth inside the ``fuel`` gauge-noise floor) never does and is a statistical finding
        under the ``fuel_flatline`` detector name, like the exact flatline it evades.

        Every sample in the window must be airborne and free of tanker contact, the fuel must
        stay above the ``flatline_floor`` glide floor throughout, the aircraft must move over
        the window (a frozen ghost burns nothing) and the window must not overlap an engine-out
        span or a refuelling event. The observed span must cover the full window, so a track
        just created by a spawn, a reset or a restart is never flagged.
        """
        window = float(SCAN_DEFAULTS["fuel_burn_window_s"])
        if not track._fuel_history:
            return None
        last = track._fuel_history[-1]
        if not last[2]:
            return None
        fence = last[0] - window - SPAN_EPSILON_S
        history = [item for item in track._fuel_history if item[0] >= fence]
        if len(history) < 5:
            return None
        if history[-1][0] - history[0][0] < window - SPAN_EPSILON_S:
            return None
        if any(not item[2] or item[3] for item in history):
            # grounded or in tanker contact at any point in the window
            return None
        last_refuel = track._fuel_refuel_last
        if (last_refuel is not None
                and last_refuel >= history[0][0] - SCAN_DEFAULTS["fuel_settle_s"]):
            return None
        if track.frames:
            spans = self._engine_glide.get(track.frames[-1].uid)
            if spans and any(
                    startup is None
                    or (shutdown <= history[-1][0] and startup >= history[0][0])
                    for shutdown, startup in spans):
                return None
        fuels = [item[1] for item in history]
        if min(fuels) <= SCAN_DEFAULTS["flatline_floor"]:
            return None
        path_m = sum(math.dist(a[4], b[4]) for a, b in zip(history, history[1:]))
        if path_m < SCAN_DEFAULTS["flatline_motion_m"]:
            return None
        peak = fuels[0]
        max_drop = 0.0
        for fuel in fuels[1:]:
            if fuel > peak:
                peak = fuel
            else:
                drop = peak - fuel
                if drop > max_drop:
                    max_drop = drop
        if max_drop >= SCAN_DEFAULTS["fuel_burn_floor"]:
            return None
        finding = Finding(
            detector="fuel_flatline",
            severity="statistical",
            detail=(f"fuel did not decrease over {window:.0f} s in the air "
                    f"(max drop {max_drop:.4f} of capacity)"),
            measured={"fuel": round(fuels[-1], 4), "max_drop": round(max_drop, 4),
                      "samples": len(history), "path_m": round(path_m, 1),
                      "type": track.frames[-1].type if track.frames else "",
                      "engine_out": False},
            expected={"min_drop": SCAN_DEFAULTS["fuel_burn_floor"],
                      "window_s": window},
        )
        if self._cooled(name, finding, history[-1][0]):
            return self._escalate(name, finding)
        return None


class ShotLedger:
    """Correlates a launch with the impact that follows it.

    Guns are deliberately outside the correlation rule: a burst does not raise one shot event
    per round, so an unmatched gun hit is normal. Gun reach is checked on its own by range.

    Every shot event of a shooter is recorded for the session, with its weapon name, weapon
    object id and event payload, and no timer expires it. A non-gun hit is a finding only when
    the shooter has no shot event at all in the session: any launch clears the hit, regardless
    of weapon name, weapon id or how long before the impact it happened (a Phoenix launch can
    be minutes older than its impact). A gun hit is excluded from this rule and checked by range
    instead.

    ``started`` is the monotonic time the ledger was created or last reset. For
    ``hit_without_shot.restart_grace_s`` seconds after that, a non-gun hit with no recorded shot
    is not reported: a bot restarted mid-sortie starts with an empty ledger, so the launches of
    already-flying weapons are gone. The grace is independent of the shot record. A gun hit is
    never gated by the grace.

    The last shot of every shooter is kept in ``last_shot`` until the ledger is reset, so a
    finding can carry the suspect's most recent launch. A finding is only raised when the
    shooter has no shot event at all, so ``last_shot`` is ``None`` there.
    """

    def __init__(self, detectors: dict | None = None):
        self.config = detectors or {}
        self.shots: dict[str, deque[tuple[float, str, int | None]]] = {}
        self.last_shot: dict[str, dict] = {}
        self._last_finding: dict[tuple[str, str], float] = {}
        self.started = time.monotonic()

    def settings(self, name: str) -> dict:
        return detector_settings(self.config, name)

    def enabled(self, name: str) -> bool:
        return bool(self.settings(name)["enabled"])

    def alert(self, name: str) -> bool:
        return bool(self.settings(name).get("alert", True))

    def reset(self) -> None:
        self.shots.clear()
        self.last_shot.clear()
        self._last_finding.clear()
        self.started = time.monotonic()

    def _cooled(self, shooter: str, finding: Finding, t: float) -> bool:
        """True when the finding is outside this shooter's cooldown for the detector."""
        cooldown = float(self.settings(finding.detector).get("cooldown_s", 30.0))
        key = (shooter, finding.detector)
        last = self._last_finding.get(key)
        if last is not None and last <= t and t - last < cooldown:
            return False
        self._last_finding[key] = t
        return True

    def record_shot(self, t: float, shooter: str, weapon: str,
                    weapon_id: int | None = None, event: dict | None = None) -> None:
        """Record one shot event of *shooter* for the whole session (no expiry)."""
        self.shots.setdefault(shooter, deque()).append((t, weapon, weapon_id))
        self.last_shot[shooter] = {"t": t, "payload": json_safe(event if event is not None else {})}

    @staticmethod
    def _normalise_weapon(name: str) -> str:
        """Lowercase and drop every character outside a-z0-9 (``AIM-9X`` == ``AIM_9X``)."""
        return "".join(ch for ch in (name or "").lower() if "a" <= ch <= "z" or "0" <= ch <= "9")

    def check_hit(self, t: float, shooter: str, weapon: str, distance: float,
                  target: str | None = None, weapon_id: int | None = None,
                  hit_event: dict | None = None) -> list[Finding]:
        findings: list[Finding] = []
        weapon = weapon or ""
        if weapon.strip().lower() == "gun":
            block = self.settings("gun_range")
            if (block["enabled"] and distance
                    and block["max_range_m"] < distance
                    <= block["max_range_m"] * GUN_FALLBACK_SANITY_FACTOR):
                finding = Finding(
                    detector="gun_range",
                    severity="critical",
                    detail=f"gun hit at {distance:.0f} m, beyond {block['max_range_m']:.0f} m",
                    measured={"distance_m": round(distance, 1), "weapon": weapon, "target": target},
                    expected={"max_range_m": block["max_range_m"]},
                )
                if self._cooled(shooter, finding, t):
                    findings.append(finding)
            return findings

        block = self.settings("hit_without_shot")
        if not block["enabled"]:
            return findings
        if self.shots.get(shooter):
            # any shot event of this shooter in the session clears the hit
            return findings
        grace = float(block.get("restart_grace_s", 180.0))
        if 0 <= t - self.started < grace:
            return findings
        last = self.last_shot.get(shooter)
        last_shot = None
        if last is not None:
            last_shot = {"age_s": round(t - last["t"], 3), "payload": last["payload"]}
        finding = Finding(
            detector="hit_without_shot",
            severity="critical",
            detail=f"hit with {weapon or 'unknown weapon'} and no shot event from the shooter "
                   f"in this session",
            measured={"weapon": weapon, "weapon_id": weapon_id,
                      "distance_m": round(distance or 0, 1), "target": target,
                      "shots_in_window": [],
                      "shot_weapon_ids": [],
                      "last_shot": last_shot,
                      "hit_event": json_safe(hit_event) if hit_event is not None else None},
            expected={"launch_event": "S_EVENT_SHOT from the shooter earlier in this session"},
        )
        if self._cooled(shooter, finding, t):
            findings.append(finding)
        return findings


def aircraft_category(value) -> int | None:
    """A DCS Group.Category value as an int, or None when absent or malformed."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def is_aircraft_unit(value) -> bool | None:
    """True for aircraft/helicopter units, False for ground/ship/train, None when unknown."""
    category = aircraft_category(value)
    if category is None:
        return None
    return category in AIRCRAFT_UNIT_CATEGORIES


class WeaponWatch:
    """Unlimited-weapons detector: ammo snapshots and S_EVENT_SHOT per player.

    The first snapshot of an aircraft is the loadout baseline, whether it is on the ground or
    airborne. A ground snapshot re-baselines on every sample and clears the shot counters; the
    first airborne snapshot after a ground sample is the takeoff baseline, so a rearm completed
    just before wheels-up is not a rise. In the air the baseline never changes: a weapon count
    that rises above it is a finding, and more shot events of a weapon than the baseline carried
    is a finding. An air start (a player whose first snapshot is airborne) has a ``warmup_s``
    second grace period: while it runs, growth is adopted into the baseline (the baseline rises
    to the highest count seen and never drops) and no rise or shot finding is reported. Shots
    fired during the warmup are counted and checked once the adopted baseline is known, on the
    first snapshot or shot after the warmup ends.

    Only aircraft and helicopter units are checked: a ground, ship or train unit (a player in a
    Combined Arms vehicle) has its baseline dropped and neither its snapshots nor its shots are
    judged; an absent category (an older sampler) keeps the aircraft rule.

    A gun shell (category 0) whose baseline count is 0 is an uninitialized gun, not a loadout:
    the type is tracked as unknown, and its first non-zero snapshot silently becomes the
    baseline instead of a rise. Once that baseline is set, further rises flag as usual. Any
    re-baseline resets the unknown set to the types with a zero count in the new snapshot; a
    non-gun weapon keeps a zero baseline as a real loadout, so a rise from 0 still flags.
    """

    def __init__(self, detectors: dict | None = None):
        self.config = detectors or {}
        self.players: dict[str, _WeaponState] = {}
        self._last_finding: dict[tuple[str, str], float] = {}

    def settings(self, name: str) -> dict:
        return detector_settings(self.config, name)

    def enabled(self, name: str) -> bool:
        return bool(self.settings(name)["enabled"])

    def alert(self, name: str) -> bool:
        return bool(self.settings(name).get("alert", True))

    def reset(self) -> None:
        self.players.clear()
        self._last_finding.clear()

    def _cooled(self, player: str, finding: Finding, t: float) -> bool:
        """True when the finding is outside this player's cooldown for the detector."""
        cooldown = float(self.settings(finding.detector).get("cooldown_s", 30.0))
        key = (player, finding.detector)
        last = self._last_finding.get(key)
        if last is not None and last <= t and t - last < cooldown:
            return False
        self._last_finding[key] = t
        return True

    @staticmethod
    def _normalise_weapon(name: str) -> str:
        """Lowercase and drop every character outside a-z0-9 (``AIM-9X`` == ``AIM_9X``)."""
        return ShotLedger._normalise_weapon(name)

    @staticmethod
    def _baseline_for(state: "_WeaponState", weapon: str) -> str | None:
        """Baseline type name matching *weapon* as the same weapon, or None when absent.

        Matching accepts an exact token match and an abbreviated shot name whose token is a
        suffix of the baseline token (``AIM-9X`` for ``weapons.missiles.AIM_9X``). A shot name
        that is a more specific extension of a baseline name (``AIM_9X`` against a carried
        ``AIM_9``) is not a match here: the family rule in ``_family_carried`` decides how much
        a base name may borrow, and a more specific name never borrows a shorter entry.
        """
        token = _weapon_token(weapon)
        if not token:
            return None
        for type_name in state.baseline:
            name_token = _weapon_token(type_name)
            if name_token == token or name_token.endswith(token):
                return type_name
        return None

    @classmethod
    def _family_carried(cls, baseline: dict[str, int], weapon: str) -> tuple[int, dict[str, int]]:
        """Effective carried count for *weapon* and the per-entry breakdown it draws on.

        A shot reported under a base name borrows every baseline variant whose normalised name
        starts with the normalised base name (``AGM_114`` draws on both ``AGM_114`` and
        ``AGM_114K``). A shot reported under a more specific name never borrows a shorter
        baseline entry. The breakdown lists every baseline entry used, sorted by name.
        """
        norm = cls._normalise_weapon(weapon)
        used: dict[str, int] = {}
        if weapon in baseline:
            used[weapon] = baseline[weapon]
        if norm:
            for type_name, count in baseline.items():
                if type_name == weapon:
                    continue
                other = cls._normalise_weapon(type_name)
                if other and other.startswith(norm):
                    used[type_name] = count
        return sum(used.values()), dict(sorted(used.items()))

    @classmethod
    def _family_root(cls, weapon: str, baseline: dict[str, int]) -> str:
        """Shortest baseline name whose normalised form prefixes *weapon*, else *weapon*."""
        norm = cls._normalise_weapon(weapon)
        root = weapon
        best: int | None = None
        if not norm:
            return root
        for type_name in baseline:
            other = cls._normalise_weapon(type_name)
            if other and norm.startswith(other):
                if best is None or len(other) < best:
                    best = len(other)
                    root = type_name
        return root

    def ammo_snapshot(self, t: float, player: str, uid: int, in_air: bool,
                      entries: Iterable[dict], aircraft_type: str = "",
                      unit_category=None) -> list[Finding]:
        """One full ammo snapshot for a player unit.

        Entries sharing a typeName are summed into one count; the first non-negative
        category seen is kept for gun-shell detection. A non-aircraft unit category drops the
        player's baseline and returns nothing.
        """
        if not self.enabled("unlimited_weapons"):
            return []
        if is_aircraft_unit(unit_category) is False:
            self.players.pop(player, None)
            return []
        state = self.players.get(player)
        if state is None or (state.uid is not None and state.uid != uid):
            state = self.players[player] = _WeaponState(uid=uid, started=t)
        if state.uid is None:
            state.uid = uid
        if aircraft_type:
            state.aircraft_type = aircraft_type
        counts: dict[str, int] = {}
        categories: dict[str, int] = {}
        for entry in entries:
            type_name = entry.get("typeName")
            if not type_name:
                continue
            try:
                category = int(entry.get("category", -1))
                count = int(entry.get("count", 0))
            except (TypeError, ValueError):
                continue
            if type_name not in categories:
                categories[type_name] = category
            elif categories[type_name] < 0 <= category:
                categories[type_name] = category
            counts[type_name] = counts.get(type_name, 0) + count
        gun_shells = 0
        gun_types: set[str] = set()
        for type_name, count in counts.items():
            if categories[type_name] == 0:
                gun_shells += count
                gun_types.add(type_name)
        in_air = bool(in_air)
        if not in_air or not state.has_baseline or state.last_in_air is False:
            first_snapshot = not state.has_baseline
            state.baseline = counts
            state.baseline_gun = gun_shells
            state.gun_unknown = {name for name in gun_types if counts[name] == 0}
            state.has_baseline = True
            state.shots.clear()
            state.last_in_air = in_air
            # Only an air start (a first snapshot taken in the air) warms up; a ground or
            # takeoff baseline is a complete loadout sample.
            state.air_start = in_air and first_snapshot
            return []
        state.last_in_air = in_air
        warmup_s = float(self.settings("unlimited_weapons").get("warmup_s", 0.0))
        if state.air_start and t - state.started < warmup_s:
            self._adopt_growth(state, counts, gun_types)
            return []
        warmup_ended = state.air_start
        if warmup_ended:
            state.air_start = False
        findings: list[Finding] = []
        # A zero-count gun shell (or one omitted from the baseline) is an uninitialized
        # gun: the first non-zero count sets the baseline instead of raising a finding.
        for type_name, count in counts.items():
            if count <= state.baseline.get(type_name, 0):
                continue
            if type_name in state.gun_unknown or (type_name in gun_types
                                                  and type_name not in state.baseline):
                previous = state.baseline.get(type_name, 0)
                state.baseline[type_name] = count
                state.gun_unknown.discard(type_name)
                state.baseline_gun += count - previous
        baseline_by_root: dict[str, dict[str, int]] = {}
        for type_name, count in state.baseline.items():
            root = self._family_root(type_name, state.baseline)
            baseline_by_root.setdefault(root, {})[type_name] = count
        current_by_root: dict[str, dict[str, int]] = {}
        for type_name, count in counts.items():
            root = self._family_root(type_name, state.baseline)
            current_by_root.setdefault(root, {})[type_name] = count
        for root in sorted(current_by_root):
            current_entries = current_by_root[root]
            current_total = sum(current_entries.values())
            family_baseline = baseline_by_root.get(root, {})
            baseline_total = sum(family_baseline.values())
            if current_total <= baseline_total:
                continue
            finding = Finding(
                detector="unlimited_weapons",
                severity="critical",
                detail=(f"ammo count of {root} rose from {baseline_total} to "
                        f"{current_total} in the air"),
                measured={"weapon": root, "count": current_total, "baseline": baseline_total,
                          "type": state.aircraft_type,
                          "carried_by_weapon": dict(sorted(family_baseline.items())),
                          "baseline_entries": self._baseline_entries(state)},
                expected={"max_count": baseline_total},
            )
            if self._cooled(player, finding, t):
                findings.append(finding)
        if warmup_ended:
            findings.extend(self._warmup_shot_findings(state, player, t))
        return findings

    @staticmethod
    def _baseline_entries(state: "_WeaponState") -> list[dict]:
        """The carried baseline as a compact sorted list of ``{weapon, count}`` dicts."""
        return [{"weapon": name, "count": count}
                for name, count in sorted(state.baseline.items())]

    @staticmethod
    def _adopt_growth(state: "_WeaponState", counts: dict[str, int],
                      gun_types: set[str]) -> None:
        """Raise the baseline to the highest count seen during an air-start warmup.

        A lower count never lowers the baseline: the pilot may already be firing while DCS
        finishes populating the loadout.
        """
        for type_name, count in counts.items():
            previous = state.baseline.get(type_name, 0)
            if count <= previous:
                continue
            state.baseline[type_name] = count
            if type_name in gun_types:
                state.gun_unknown.discard(type_name)
                state.baseline_gun += count - previous

    def _warmup_shot_findings(self, state: "_WeaponState", shooter: str,
                              t: float) -> list[Finding]:
        """Check shots counted during the warmup against the adopted baseline."""
        findings: list[Finding] = []
        for key, shots in state.shots.items():
            if key == "gun":
                label, carried = "Gun", state.baseline_gun
                carried_by_weapon = {"Gun": carried} if carried else {}
            else:
                label = key
                carried, carried_by_weapon = self._family_carried(state.baseline, key)
            if shots <= carried:
                continue
            finding = self._shot_finding(state, label, carried, shots, carried_by_weapon)
            if self._cooled(shooter, finding, t):
                findings.append(finding)
        return findings

    def _shot_finding(self, state: "_WeaponState", label: str, carried: int,
                      shots: int, carried_by_weapon: dict[str, int]) -> Finding:
        return Finding(
            detector="unlimited_weapons",
            severity="critical",
            detail=f"fired {shots} rounds of {label}; loadout held {carried}",
            measured={"weapon": label, "shots": shots, "carried": carried,
                      "carried_by_weapon": carried_by_weapon,
                      "baseline_entries": self._baseline_entries(state)},
            expected={"max_shots": carried},
        )

    def record_shot(self, t: float, shooter: str, weapon: str,
                    unit_category=None) -> list[Finding]:
        """One S_EVENT_SHOT for a player; a finding when shots exceed the carried loadout.

        A non-aircraft unit category drops the player's baseline and returns nothing.
        """
        if not self.enabled("unlimited_weapons"):
            return []
        if is_aircraft_unit(unit_category) is False:
            self.players.pop(shooter, None)
            return []
        state = self.players.get(shooter)
        if state is None or not state.has_baseline:
            return []
        raw = (weapon or "").strip()
        if raw.lower() in ("gun", ""):
            carried = state.baseline_gun
            if carried <= 0:
                return []
            key = "gun"
            label = "Gun"
            carried_by_weapon = {"Gun": carried} if carried else {}
        else:
            matched = self._baseline_for(state, raw)
            if matched is None:
                key = _weapon_token(raw)
                label = raw
            else:
                key = label = matched
            carried, carried_by_weapon = self._family_carried(state.baseline, key)
        state.shots[key] = state.shots.get(key, 0) + 1
        shots = state.shots[key]
        if state.air_start and state.last_in_air:
            warmup_s = float(self.settings("unlimited_weapons").get("warmup_s", 0.0))
            if t - state.started < warmup_s:
                # Counted, but not checked against a baseline that is still being adopted.
                return []
        if shots <= carried:
            return []
        finding = self._shot_finding(state, label, carried, shots, carried_by_weapon)
        if self._cooled(shooter, finding, t):
            return [finding]
        return []


@dataclass(slots=True)
class _WeaponState:
    uid: int | None = None
    baseline: dict[str, int] = field(default_factory=dict)
    baseline_gun: int = 0
    gun_unknown: set[str] = field(default_factory=set)
    has_baseline: bool = False
    shots: dict[str, int] = field(default_factory=dict)
    aircraft_type: str = ""
    last_in_air: bool | None = None
    air_start: bool = False
    started: float = 0.0


def _weapon_token(value: str) -> str:
    return (value or "").strip().lower().replace("-", "_")


def _weapon_tokens_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return a == b or a.endswith(b) or b.endswith(a) or a.startswith(b) or b.startswith(a)


def owner_byte(object_id: object) -> int | None:
    """The low byte of a DCS internal object id, or ``None`` when it is not a positive integer.

    The low byte is the owner index: 1 for AI and mission-owned objects, the player's mission id
    for an object a player owns. A missing, negative, boolean or non-integer id never decides an
    ownership check.
    """
    if isinstance(object_id, int) and not isinstance(object_id, bool) and object_id > 0:
        return object_id & 0xFF
    return None


class WeaponOwnerWatch:
    """Checks that a weapon's owner byte equals the owner byte of the event initiator.

    Both the weapon object id and the initiator's internal object id carry an owner index in
    their low byte: 1 for AI and mission-owned objects, the player's mission id for a player-
    owned object. A weapon fired by an initiator must carry the same owner byte as that
    initiator: 1==1 for AI on both sides; a weapon with owner 1 fired by a player initiator is
    a mismatch, as is a player weapon fired by another owner. An id that is missing,
    non-positive, boolean or non-integer on either side never produces a finding.

    One incident is raised per ``injected_spawn.cooldown_s`` window. A weapon id is checked
    once, so the hit or kill that follows its shot does not repeat the incident.
    """

    MAX_SEEN = 4096

    def __init__(self, detectors: dict | None = None):
        self.block = detector_settings(detectors, "injected_spawn")
        self._seen: deque[int] = deque()
        self._seen_ids: set[int] = set()
        self._last_finding: float | None = None
        self._pending: Finding | None = None
        self._pending_at: float | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.block["enabled"])

    @property
    def pending(self) -> bool:
        return self._pending is not None

    def reset(self) -> None:
        self._seen.clear()
        self._seen_ids.clear()
        self._last_finding = None
        self._pending = None
        self._pending_at = None

    def _remember(self, weapon_id: int) -> None:
        if weapon_id in self._seen_ids:
            return
        self._seen.append(weapon_id)
        self._seen_ids.add(weapon_id)
        while len(self._seen) > self.MAX_SEEN:
            self._seen_ids.discard(self._seen.popleft())

    def check(self, t: float, weapon_id: object, shooter: str,
              initiator_id: object, weapon: str = "", *,
              unit_player_id: object = None, unit_player_name: str = "") -> Finding | None:
        """Check one weapon object id against the owner the firing unit expects at time *t*.

        ``initiator_id`` is the initiator's internal object id (``initiator.unit.id_``, fallback
        ``initiator.object_id``); its low byte is the owner the weapon must carry. When
        ``unit_player_id`` names the active player sitting in that unit (a Combined Arms player
        in a server-spawned vehicle), the weapon must carry that player's id instead.
        """
        if not self.enabled or self._pending is not None:
            return None
        weapon_owner = owner_byte(weapon_id)
        initiator_owner = owner_byte(initiator_id)
        if weapon_owner is None or initiator_owner is None:
            return None
        player_owner = None
        if (isinstance(unit_player_id, int) and not isinstance(unit_player_id, bool)
                and unit_player_id > 0):
            player_owner = unit_player_id
        expected_owner = player_owner if player_owner is not None else initiator_owner
        if weapon_owner == expected_owner:
            return None
        if weapon_id in self._seen_ids:
            return None
        self._remember(int(weapon_id))
        cooldown = float(self.block["cooldown_s"])
        if self._last_finding is not None:
            if t < self._last_finding:
                self._last_finding = None       # the mission clock went backwards
            elif t - self._last_finding < cooldown:
                return None
        self._pending_at = t
        measured = {"weapon": weapon, "weapon_id": weapon_id,
                    "weapon_owner_byte": weapon_owner,
                    "initiator_object_id": initiator_id,
                    "initiator_owner_byte": initiator_owner,
                    "shooter": shooter}
        if player_owner is not None:
            measured["unit_player"] = unit_player_name
            measured["unit_player_id"] = player_owner
            detail = (f"weapon {weapon or 'unknown'} object id {weapon_id} has owner "
                      f"{weapon_owner} but the player in the unit has owner {expected_owner}")
        else:
            detail = (f"weapon {weapon or 'unknown'} object id {weapon_id} has owner "
                      f"{weapon_owner} but the initiator has owner {initiator_owner}")
        self._pending = Finding(
            detector="injected_spawn",
            severity="critical",
            detail=detail,
            measured=measured,
            expected={"weapon_owner_byte": expected_owner},
        )
        return self._pending

    def confirm(self) -> None:
        """Commit a raised finding: the server cooldown starts at its mission time."""
        if self._pending_at is not None:
            self._last_finding = self._pending_at
        self._pending = None
        self._pending_at = None

    def rearm(self) -> None:
        """Withdraw a finding whose alert never landed; the retry re-delivers the same finding."""
        self._pending = None


class SpawnWatch:
    """Counts births of objects that arrived with no initiator at all.

    A unit the mission itself creates is always born with an initiator the script can name, so a
    birth payload without that key is an object injected from outside the mission. One such event
    is noise; a burst of them is an incident. The cooldown turns a burst into one finding instead
    of one finding per unit.
    """

    def __init__(self, detectors: dict | None = None):
        self.block = detector_settings(detectors, "injected_spawn")
        self.events: deque[float] = deque()
        self._last_finding: float | None = None
        self._pending: float | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.block["enabled"])

    @property
    def alert(self) -> bool:
        return bool(self.block["alert"])

    def reset(self) -> None:
        self.events.clear()
        self._last_finding = None
        self._pending = None

    @property
    def pending(self) -> bool:
        """True while a raised finding waits for its alert to land."""
        return self._pending is not None

    def confirm(self) -> None:
        """Commit a raised finding: its burst is spent and the cooldown starts at its last birth."""
        if self.events:
            self._last_finding = self.events[-1]
        self.events.clear()
        self._pending = None

    def rearm(self) -> None:
        """Withdraw a finding whose alert never landed.

        The burst stays in ``events`` and no cooldown is started, so the next un-attributed
        birth re-raises the same burst instead of being suppressed for the whole cooldown.
        """
        self._pending = None

    def feed(self, t: float) -> Finding | None:
        """One un-attributed birth at mission time *t*; a finding when the threshold is reached."""
        if not self.enabled:
            return None
        if self.events and t < self.events[-1]:
            # the mission clock went backwards: a new mission, a reload
            self.reset()
        window = float(self.block["window_s"])
        threshold = int(self.block["min_events"])
        cooldown = float(self.block["cooldown_s"])
        self.events.append(t)
        horizon = t - window
        while self.events and self.events[0] < horizon:
            self.events.popleft()
        if self._pending is not None:
            # this burst already has a finding; the caller has to confirm or re-arm it first
            return None
        if len(self.events) < threshold:
            return None
        if self._last_finding is not None and t - self._last_finding < cooldown:
            return None
        count = len(self.events)
        self._pending = t
        return Finding(
            detector="injected_spawn",
            severity="critical",
            detail=f"{count} objects were born in {window:.0f} s with no initiator, so the mission "
                   f"did not create them",
            measured={"events": count, "window_s": window},
            expected={"min_events": threshold},
        )


def load_weapon_allowlist(path: str | None = None) -> dict[str, frozenset[str]]:
    """Load the allowed-weapons data file: aircraft typeName -> set of allowed weapon typeNames.

    An absent path argument selects the file shipped with the plugin. The file may be the flat
    mapping or wrap it under an ``"aircraft"`` object. Non-string keys and non-string or empty
    weapon entries are dropped; an oversized file or invalid JSON raises.
    """
    target = path or DEFAULT_ALLOWLIST_FILE
    if not os.path.isfile(target):
        raise FileNotFoundError(f"allowed-weapons data file not found: {target}")
    size = os.path.getsize(target)
    if size > MAX_ALLOWLIST_BYTES:
        raise ValueError(f"allowed-weapons data file is {size} bytes, above {MAX_ALLOWLIST_BYTES}")
    with open(target, encoding="utf-8") as handle:
        raw = json.load(handle)
    if isinstance(raw, dict) and isinstance(raw.get("aircraft"), dict):
        raw = raw["aircraft"]
    if not isinstance(raw, dict):
        raise ValueError("allowed-weapons data file root must be a JSON object")
    result: dict[str, frozenset[str]] = {}
    for aircraft, weapons in raw.items():
        if not isinstance(aircraft, str) or not aircraft.strip():
            continue
        if not isinstance(weapons, (list, tuple)):
            continue
        names = {weapon for weapon in weapons if isinstance(weapon, str) and weapon}
        result[aircraft.strip()] = frozenset(names)
    return result


def parse_weapon_exemptions(raw) -> tuple[dict[str, tuple[str, ...]], bool]:
    """Per-aircraft weapon exemption patterns from the configured value.

    Returns ``(exemptions, legacy)``: ``exemptions`` maps an aircraft typeName to the tuple of
    shell-style weapon patterns of that aircraft only; ``legacy`` is True when *raw* is the
    retired flat list form, which grants no exemption. A non-mapping value and malformed
    entries (non-string aircraft key, non-list value, non-string or empty pattern) are dropped.
    """
    if isinstance(raw, (list, tuple)):
        return {}, True
    if not isinstance(raw, dict):
        return {}, False
    result: dict[str, tuple[str, ...]] = {}
    for aircraft, patterns in raw.items():
        if not isinstance(aircraft, str) or not aircraft.strip():
            continue
        if not isinstance(patterns, (list, tuple)):
            continue
        clean = tuple(pattern for pattern in patterns if isinstance(pattern, str) and pattern)
        if clean:
            result[aircraft.strip()] = clean
    return result, False


class AllowedWeaponsWatch:
    """Weapons a carried loadout or a shot uses that the aircraft type does not allow.

    The allowlist maps an aircraft typeName to the set of weapon typeNames its DCS module
    declares. A weapon that appears in the ammo snapshot or in an S_EVENT_SHOT and is neither
    allowed for the aircraft nor exempted raises a statistical finding. An aircraft type
    missing from the allowlist, an aircraft type whose allowlist is empty, an empty weapon
    name and a weapon unknown to the whole data file never raise a finding. The same
    (player, aircraft, weapon) tuple is reported once per connection session; an
    aircraft-type change resets that memory.

    ``exemptions`` maps an aircraft typeName to the shell-style patterns (``*``, ``?``,
    ``[seq]``) exempted on that aircraft only, matched case-sensitively against the full weapon
    typeName with ``fnmatch.fnmatchcase``; a plain weapon typeName is an exact match. An
    aircraft not listed gets no exemption. Exemptions are the server owner's decision.

    ``set_allowlist`` replaces the matrix without touching the session memory: findings
    already reported stay reported, escalation counts survive and a suspended detector resumes
    on the swap. ``suspend`` silences checks while a matrix refresh is pending so no finding is
    raised against a matrix already known to be superseded; weapons seen while suspended are
    not remembered, so a still-disallowed weapon is reported again after the swap.
    """

    def __init__(self, detectors: dict | None = None,
                 allowlist: dict[str, Iterable[str]] | None = None):
        self.config = detectors or {}
        self.block = detector_settings(self.config, "allowed_weapons")
        self.suspended = False
        self.allowlist: dict[str, frozenset[str]] = {}
        self.known: frozenset[str] = frozenset()
        self.set_allowlist(allowlist)
        self.exemptions, _legacy = parse_weapon_exemptions(self.block.get("exemptions"))
        self._seen: dict[str, tuple[str, set[str]]] = {}
        self._statistical: dict[str, int] = {}
        self._last_finding: dict[tuple[str, str], float] = {}

    def set_allowlist(self, allowlist: dict[str, Iterable[str]] | None) -> None:
        """Swap the allowlist and its known-weapon set atomically, keeping session memory."""
        replacement: dict[str, frozenset[str]] = {}
        for aircraft, weapons in (allowlist or {}).items():
            if isinstance(aircraft, str) and isinstance(weapons, (list, tuple, set, frozenset)):
                replacement[aircraft.strip()] = frozenset(
                    weapon for weapon in weapons if isinstance(weapon, str) and weapon)
        known = frozenset(
            weapon for weapons in replacement.values() for weapon in weapons)
        self.allowlist = replacement
        self.known = known
        self.suspended = False

    def suspend(self) -> None:
        """Ignore checks until the next allowlist swap (a matrix refresh is pending)."""
        self.suspended = True

    def resume(self) -> None:
        """Re-enable checks against the current allowlist."""
        self.suspended = False

    def settings(self, name: str) -> dict:
        return detector_settings(self.config, name)

    @property
    def enabled(self) -> bool:
        return bool(self.block["enabled"])

    @property
    def alert(self) -> bool:
        return bool(self.block["alert"])

    def reset(self) -> None:
        self._seen.clear()
        self._statistical.clear()
        self._last_finding.clear()
        self.suspended = False

    def clear_session(self, player: str | None = None) -> None:
        """Forget the connection-session memory for one player, or for every player."""
        if player is None:
            self.reset()
            return
        self._seen.pop(player, None)
        self._statistical.pop(player, None)
        for key in [key for key in self._last_finding if key[0] == player]:
            del self._last_finding[key]

    def exempt(self, aircraft: str, weapon: str) -> bool:
        patterns = self.exemptions.get(aircraft)
        if not patterns:
            return False
        return any(fnmatch.fnmatchcase(weapon, pattern) for pattern in patterns)

    def _cooled(self, player: str, finding: Finding, t: float) -> bool:
        cooldown = float(self.block.get("cooldown_s", 30.0))
        key = (player, finding.detector)
        last = self._last_finding.get(key)
        if last is not None and last <= t and t - last < cooldown:
            return False
        self._last_finding[key] = t
        return True

    def _escalate(self, player: str, finding: Finding) -> Finding:
        count = self._statistical.get(player, 0) + 1
        self._statistical[player] = count
        if count >= REPETITION_ESCALATION:
            finding.severity = "critical"
            finding.detail = (f"repeated {REPETITION_ESCALATION}x in this session: "
                              f"{finding.detail}")
        return finding

    def _check(self, t: float, player: str, aircraft_type: str,
               weapons: Iterable[str], source: str) -> list[Finding]:
        if not self.enabled or self.suspended:
            return []
        aircraft = (aircraft_type or "").strip() if isinstance(aircraft_type, str) else ""
        if not aircraft:
            return []
        allowed = self.allowlist.get(aircraft)
        if not allowed:
            return []
        state = self._seen.get(player)
        if state is None or state[0] != aircraft:
            state = self._seen[player] = (aircraft, set())
        seen = state[1]
        findings: list[Finding] = []
        for weapon in weapons:
            if not isinstance(weapon, str) or not weapon:
                continue
            if weapon in seen or weapon in allowed:
                continue
            if weapon not in self.known:
                continue
            if self.exempt(aircraft, weapon):
                continue
            seen.add(weapon)
            finding = Finding(
                detector="allowed_weapons",
                severity="statistical",
                detail=f"{aircraft} carried or fired {weapon}, which its DCS loadout does not "
                       f"allow",
                measured={"aircraft": aircraft, "weapon": weapon, "source": source},
                expected={"allowlist": "weapon not listed for this aircraft"},
            )
            if self._cooled(player, finding, t):
                findings.append(self._escalate(player, finding))
        return findings

    def ammo_snapshot(self, t: float, player: str, aircraft_type: str,
                      entries: Iterable[dict]) -> list[Finding]:
        """Check a player's carried ammo snapshot against the aircraft allowlist."""
        weapons: list[str] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            weapon = entry.get("typeName")
            if not isinstance(weapon, str) or not weapon:
                continue
            try:
                count = int(entry.get("count", 0))
            except (TypeError, ValueError):
                continue
            if count > 0:
                weapons.append(weapon)
        return self._check(t, player, aircraft_type, weapons, "ammo")

    def record_shot(self, t: float, player: str, aircraft_type: str,
                    weapon: str) -> list[Finding]:
        """Check one fired weapon name against the aircraft allowlist."""
        return self._check(t, player, aircraft_type, [weapon], "shot")
