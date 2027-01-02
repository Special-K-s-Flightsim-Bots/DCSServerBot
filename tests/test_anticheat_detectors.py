"""Pins for the anticheat detector logic.

The module under test is framework-free on purpose: these tests import detectors.py directly
and never build a bot, a server or a database.
"""
from __future__ import annotations

import importlib.util
import math
import sys

from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "plugins" / "anticheat" / "detectors.py"


def load_detectors():
    spec = importlib.util.spec_from_file_location("anticheat_detectors", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves the defining module through sys.modules, so register before exec
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


detectors = load_detectors()
Frame = detectors.Frame
DetectorSet = detectors.DetectorSet
ShotLedger = detectors.ShotLedger


def frame(t: float, fuel: float = 0.5, pos=(0.0, 5000.0, 0.0), vel=(250.0, 0.0, 0.0),
          name: str = "Pilot1", utype: str = "FA-18C_hornet", uid: int = 1,
          in_air: bool = True, on_tanker: bool = False, life: float = 1.0) -> Frame:
    return Frame(t=t, name=name, type=utype, fuel=fuel, life=life, pos=pos, vel=vel,
                 uid=uid, in_air=in_air, on_tanker=on_tanker)


def fuel_run(start: float, count: int, fuel_at, dt: float = 0.2, **kwargs) -> list[Frame]:
    """Airborne frames whose fuel follows ``fuel_at`` (called with seconds since ``start``)."""
    frames = []
    for i in range(count):
        t = start + i * dt
        frames.append(frame(t=t, fuel=fuel_at(t), pos=(250.0 * t, 5000.0, 0.0), **kwargs))
    return frames


def straight_run(count: int = 6, dt: float = 0.2, fuel_step: float = -0.001,
                 fuel_start: float = 0.5, start_t: float = 0.0):
    """A plausible straight and level run: position matches velocity, fuel burns down."""
    frames = []
    for i in range(count):
        t = start_t + i * dt
        frames.append(frame(t=t, fuel=fuel_start + i * fuel_step, pos=(250.0 * t, 5000.0, 0.0)))
    return frames


def turn_run(degrees_per_step: float, count: int = 8, dt: float = 0.2, speed: float = 250.0):
    """Frames flying a circle, so the turn rate implies a known load factor."""
    frames = []
    heading = 0.0
    x = y = 0.0
    for i in range(count):
        vel = (speed * math.cos(heading), 0.0, speed * math.sin(heading))
        frames.append(frame(t=i * dt, pos=(x, 5000.0, y), vel=vel))
        heading += math.radians(degrees_per_step)
        x += vel[0] * dt
        y += vel[2] * dt
    return frames


def speed_run(mps: float, count: int = 3, dt: float = 0.2, start_t: float = 0.0,
              in_air: bool = True, utype: str = "FA-18C_hornet"):
    """Straight and level frames at a fixed true airspeed, positions matching velocity."""
    frames = []
    for i in range(count):
        t = start_t + i * dt
        frames.append(frame(t=t, pos=(mps * t, 5000.0, 0.0), vel=(mps, 0.0, 0.0),
                            in_air=in_air, utype=utype))
    return frames


def dive_speed_run(mps: float, descent: float, count: int = 3, dt: float = 0.2,
                   start_t: float = 0.0, utype: str = "F-16C_50"):
    """Frames at a fixed true airspeed whose vertical speed is -descent (negative y)."""
    horizontal = math.sqrt(max(mps ** 2 - descent ** 2, 0.0))
    frames = []
    for i in range(count):
        t = start_t + i * dt
        frames.append(frame(t=t, pos=(horizontal * t, 5000.0, 0.0),
                            vel=(horizontal, -descent, 0.0), utype=utype))
    return frames


# -- D-01 fuel ------------------------------------------------------------------------------
def fuel_finding(frames):
    return [f for _, f in DetectorSet().feed(frames)]


def test_fuel_rise_is_a_critical_finding():
    # 0.55 held for more than the 8 s give-up: the step is evidence, not a glitch
    findings = fuel_finding(fuel_run(0.0, 60, lambda t: 0.50 if t < 0.4 else 0.55))
    assert [f.detector for f in findings] == ["fuel"]
    assert findings[0].severity == "critical"
    assert findings[0].measured["rise"] == 0.05


def test_fuel_rise_inside_the_give_up_window_is_not_yet_evidence():
    assert fuel_finding(fuel_run(0.0, 20, lambda t: 0.50 if t < 0.4 else 0.55)) == []


def test_normal_fuel_burn_is_silent():
    assert DetectorSet().feed(straight_run(count=10)) == []


def test_gauge_noise_rise_is_not_a_finding():
    """0.6497 -> 0.6509 (0.12 % of capacity) is gauge quantisation, not a refuel."""
    frames = fuel_run(0.0, 60, lambda t: 0.6497 if t < 0.4 else 0.6509, utype="MiG-29S")
    assert fuel_finding(frames) == []


def test_large_in_air_rise_still_is_a_finding():
    findings = fuel_finding(fuel_run(0.0, 60, lambda t: 0.50 if t < 0.4 else 0.80))
    assert [f.detector for f in findings] == ["fuel"]
    assert findings[0].measured["rise"] == 0.3


def test_cumulative_small_rises_add_up_past_the_floor():
    """20 steps of +0.005 end 0.1 above the baseline: the baseline stays the minimum."""
    frames = fuel_run(0.0, 20, lambda t: 0.50 + 0.005 * int(t), dt=1.0)
    findings = fuel_finding(frames)
    assert [f.detector for f in findings] == ["fuel"]
    assert findings[0].measured["baseline"] == 0.5


def test_reading_at_the_glide_floor_is_never_a_rise_baseline():
    """A reading at or below the 5 % glide floor is not a credible level: 0.05 -> 0.50 is no rise."""
    detections = DetectorSet()
    frames = fuel_run(0.0, 3, lambda t: 0.05)
    frames += fuel_run(0.6, 60, lambda t: 0.50)
    assert detections.feed(frames) == []
    assert detections.tracks["Pilot1"]._fuel_min == 0.50


def test_fuel_finding_respects_the_cooldown():
    detections = DetectorSet({"fuel": {"cooldown_s": 30.0}})
    first = detections.feed(fuel_run(0.0, 60, lambda t: 0.50 if t < 0.4 else 0.55))
    second = detections.feed(fuel_run(12.2, 60, lambda t: 0.60))
    assert len(first) == 1
    assert second == []


def test_ground_refuel_is_never_a_finding():
    """Fuel added on the ground, then a take-off, is legal and must not be compared across."""
    frames = [frame(t=0.0, fuel=0.20, pos=(0.0, 5000.0, 0.0)),
              frame(t=0.2, fuel=0.199, pos=(50.0, 5000.0, 0.0))]
    frames += [frame(t=0.4 + i * 0.2, fuel=0.30 + 0.07 * i, pos=(250.0 * (0.4 + i * 0.2), 5000.0, 0.0),
                    in_air=False) for i in range(11)]
    frames += fuel_run(2.6, 60, lambda t: 1.0 - 0.0005 * t)
    assert DetectorSet().feed(frames) == []


def test_aar_on_a_tanker_is_never_a_finding():
    frames = fuel_run(0.0, 60, lambda t: 0.40 + min(t / 60.0, 1.0) * 0.40, on_tanker=True)
    assert DetectorSet().feed(frames) == []


def test_respawn_with_full_tanks_is_never_a_finding():
    frames = fuel_run(0.0, 5, lambda t: 0.30, uid=1)
    frames += fuel_run(1.0, 40, lambda t: 1.0 - 0.0005 * t, uid=2)
    assert DetectorSet().feed(frames) == []


def test_one_off_gauge_glitch_is_dropped():
    frames = fuel_run(0.0, 3, lambda t: 0.50)
    frames += fuel_run(0.6, 25, lambda t: 0.504)      # 4.8 s, inside the 8 s give-up
    frames += fuel_run(5.6, 40, lambda t: 0.50)
    assert DetectorSet().feed(frames) == []


def test_an_empty_spawn_reading_is_not_a_baseline():
    """Ka-50_3 spawn reports fuel 0.0 before the loadout is initialised, then the real level."""
    detections = DetectorSet()
    frames = fuel_run(0.0, 3, lambda t: 0.0, utype="Ka-50_3")
    frames += fuel_run(0.6, 60, lambda t: 0.8309, utype="Ka-50_3")
    assert detections.feed(frames) == []
    assert detections.tracks["Pilot1"]._fuel_min == 0.8309


def test_a_real_rise_after_a_credible_baseline_still_fires():
    """An empty spawn frame ahead of the real level does not hide a later in-air rise."""
    detections = DetectorSet()
    frames = fuel_run(0.0, 3, lambda t: 0.0)
    frames += fuel_run(2.2, 5, lambda t: 0.30)          # settled, credible baseline
    frames += fuel_run(3.2, 60, lambda t: 0.80)
    findings = [f for _, f in detections.feed(frames)]
    assert [f.detector for f in findings] == ["fuel"]
    assert findings[0].measured["baseline"] == 0.3
    assert findings[0].measured["rise"] == 0.5


def test_empty_reading_then_real_level_then_burn_is_silent():
    """0.0 -> 0.83 -> 0.30: the burn lowers the baseline from the credible level, no finding."""
    detections = DetectorSet()
    frames = fuel_run(0.0, 3, lambda t: 0.0)
    frames += fuel_run(0.6, 5, lambda t: 0.83)
    frames += fuel_run(1.6, 40, lambda t: 0.30)
    assert detections.feed(frames) == []
    assert detections.tracks["Pilot1"]._fuel_min == 0.30


def test_a_partial_reading_after_an_empty_first_sample_settles():
    """A bot restart mid-flight can report 0, then a partial level, then the true one."""
    detections = DetectorSet()
    frames = fuel_run(0.0, 2, lambda t: 0.0)
    frames += fuel_run(0.4, 1, lambda t: 0.20)
    frames += fuel_run(0.6, 60, lambda t: 0.8309)
    assert detections.feed(frames) == []
    assert detections.tracks["Pilot1"]._fuel_min == 0.8309


def test_a_rise_after_the_post_restart_settle_still_fires():
    detections = DetectorSet()
    frames = fuel_run(0.0, 2, lambda t: 0.0)
    frames += fuel_run(0.4, 10, lambda t: 0.83)          # inside the 2 s settle
    frames += fuel_run(2.4, 60, lambda t: 1.00)          # after settle: a real rise
    findings = [f for _, f in detections.feed(frames)]
    assert [f.detector for f in findings] == ["fuel"]
    assert findings[0].measured["baseline"] == 0.83
    assert findings[0].measured["rise"] == 0.17


def test_an_empty_reading_never_lowers_a_credible_baseline():
    """A mid-flight 0.0 sample is not a credible level; the real baseline survives it."""
    detections = DetectorSet()
    frames = fuel_run(0.0, 5, lambda t: 0.30)
    frames += fuel_run(1.0, 3, lambda t: 0.0)
    frames += fuel_run(1.6, 60, lambda t: 0.80)
    findings = [f for _, f in detections.feed(frames)]
    assert [f.detector for f in findings] == ["fuel"]
    assert findings[0].measured["baseline"] == 0.3


def test_slow_drip_below_the_per_sample_gate_is_still_caught():
    # 0.05 %/s: no single sample clears the 1 % gauge floor, but the baseline comparison does
    frames = fuel_run(0.0, 200, lambda t: 0.60 + 0.0005 * t)
    findings = fuel_finding(frames)
    assert [f.detector for f in findings] == ["fuel"]
    assert findings[0].measured["rise"] > 0.01


def test_fuel_flatline_is_statistical_only():
    detections = DetectorSet({"fuel_flatline": {"window_s": 2.0, "cooldown_s": 1.0}})
    detections.feed(straight_run(count=20, fuel_step=0.0))
    findings = detections.flatlines()
    assert findings
    assert all(f.severity == "statistical" for _, f in findings)


def test_constant_empty_fuel_is_never_a_flatline():
    """An out-of-fuel glide is constant 0.0 at speed: a legal state, not a finding."""
    detections = DetectorSet({"fuel_flatline": {"window_s": 2.0, "cooldown_s": 1.0}})
    detections.feed(straight_run(count=20, fuel_step=0.0, fuel_start=0.0))
    assert detections.flatlines() == []


def test_constant_nonzero_fuel_is_still_a_flatline():
    detections = DetectorSet({"fuel_flatline": {"window_s": 2.0, "cooldown_s": 1.0}})
    detections.feed(straight_run(count=20, fuel_step=0.0, fuel_start=0.5))
    assert [f.detector for _, f in detections.flatlines()] == ["fuel_flatline"]


def test_fuel_dropping_to_zero_inside_the_window_is_never_a_flatline():
    detections = DetectorSet({"fuel_flatline": {"window_s": 2.0, "cooldown_s": 1.0}})
    frames = straight_run(count=10, fuel_step=-0.05, fuel_start=0.5) + \
        straight_run(count=10, fuel_step=0.0, fuel_start=0.0, start_t=2.0)
    detections.feed(frames)
    assert detections.flatlines() == []


def test_constant_fuel_over_a_short_track_is_not_a_flatline():
    """15 samples over 3 s (a fresh or recently reset track) is not 60 s of flat fuel."""
    detections = DetectorSet({"fuel_flatline": {"window_s": 60.0, "cooldown_s": 1.0}})
    detections.feed(straight_run(count=15, dt=0.2, fuel_step=0.0, fuel_start=1.5704))
    assert detections.flatlines() == []


def test_flatline_requires_the_observed_span_to_cover_the_window():
    """Constant fuel whose distinct flush times span the whole window is a finding."""
    detections = DetectorSet({"fuel_flatline": {"window_s": 2.0, "cooldown_s": 1.0}})
    detections.feed(straight_run(count=11, dt=0.2, fuel_step=0.0, fuel_start=1.5704))
    assert [f.detector for _, f in detections.flatlines()] == ["fuel_flatline"]


def test_constant_fuel_just_short_of_the_window_is_not_a_flatline():
    detections = DetectorSet({"fuel_flatline": {"window_s": 2.0, "cooldown_s": 1.0}})
    detections.feed(straight_run(count=10, dt=0.2, fuel_step=0.0, fuel_start=1.5704))
    assert detections.flatlines() == []


def _flatline_window(fuel: float, window_s: float = 60.0):
    """Constant fuel over a full default window at 5 Hz."""
    count = int(round(window_s / 0.2)) + 1
    return straight_run(count=count, dt=0.2, fuel_step=0.0, fuel_start=fuel)


def test_constant_residual_fuel_below_the_glide_floor_is_never_a_flatline():
    """A flamed-out F-14 gliding on trapped fuel at 2.44 % burns nothing: no finding."""
    detections = DetectorSet({})
    detections.feed(_flatline_window(0.0244))
    assert detections.flatlines() == []


def test_constant_fuel_at_the_glide_floor_is_never_a_flatline():
    """The floor is inclusive: a reading of exactly 0.05 is legal."""
    detections = DetectorSet({})
    detections.feed(_flatline_window(0.05))
    assert detections.flatlines() == []


def test_constant_fuel_above_the_glide_floor_is_still_a_flatline():
    detections = DetectorSet({})
    detections.feed(_flatline_window(0.06))
    assert [f.detector for _, f in detections.flatlines()] == ["fuel_flatline"]


def test_burning_fuel_is_never_a_flatline():
    detections = DetectorSet({"fuel_flatline": {"window_s": 2.0, "cooldown_s": 1.0}})
    detections.feed(straight_run(count=20, dt=0.2, fuel_step=-0.002, fuel_start=0.5))
    assert detections.flatlines() == []


def test_frozen_aircraft_with_constant_fuel_is_never_a_flatline():
    """A ghost unit left by a dropped client: fuel constant AND position frozen."""
    frames = [frame(t=float(i), fuel=0.5, pos=(100.0, 5000.0, 0.0)) for i in range(61)]
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []


def test_drifting_ghost_with_constant_fuel_is_never_a_flatline():
    """A stalled client's ghost drifts 1.1-1.5 m over the 60 s window: below the 50 m floor."""
    for total_m in (1.1, 1.5):
        # linear drift spread over the window: ~0.02 m per 1 s sample
        step = total_m / 60.0
        frames = [frame(t=float(i), fuel=0.5292, pos=(100.0 + step * i, 5000.0, 0.0))
                  for i in range(61)]
        detections = DetectorSet({})
        detections.feed(frames)
        assert detections.flatlines() == [], f"{total_m} m drift over 60 s must not flag"


def test_just_under_the_motion_floor_is_never_a_flatline():
    """49 m summed path over the window stays under the built-in 50 m face."""
    step = 49.0 / 60.0
    frames = [frame(t=float(i), fuel=0.5, pos=(step * i, 5000.0, 0.0)) for i in range(61)]
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []


def test_just_above_the_motion_floor_is_still_a_flatline():
    """51 m summed path over the window clears the floor and is a finding."""
    step = 51.0 / 60.0
    frames = [frame(t=float(i), fuel=0.5, pos=(step * i, 5000.0, 0.0)) for i in range(61)]
    detections = DetectorSet({})
    detections.feed(frames)
    findings = detections.flatlines()
    assert [f.detector for _, f in findings] == ["fuel_flatline"]
    assert findings[0][1].measured["path_m"] == 51.0


def test_moving_aircraft_with_constant_fuel_is_still_a_flatline():
    """The original constant-fuel cheat keeps moving and is still found."""
    frames = [frame(t=float(i), fuel=0.5, pos=(250.0 * i, 5000.0, 0.0)) for i in range(61)]
    detections = DetectorSet({})
    detections.feed(frames)
    findings = detections.flatlines()
    assert [f.detector for _, f in findings] == ["fuel_flatline"]
    assert findings[0][1].measured["path_m"] == 15000.0


# -- D-01 (flatline half): rotary-wing and low speed ---------------------------------------
HELI_FUEL = 0.28823289275169   # the SA342L reading from the field excerpt
HELI_TYPE = "SA342L"
HELI_UID = 16791318


def _heli(t: float, fuel: float = HELI_FUEL, *, in_air: bool = True,
          speed: float = 30.0, uid: int = HELI_UID, utype: str = HELI_TYPE) -> Frame:
    """One SA342L-style frame: a helicopter flying far below the old 60 m/s gate."""
    return frame(t=t, fuel=fuel, pos=(speed * t, 100.0, 0.0),
                 vel=(speed if in_air else 0.0, 0.0, 0.0),
                 utype=utype, uid=uid, in_air=in_air)


def test_fuel_flatline_covers_a_flying_helicopter():
    """A Gazelle at ~30 m/s with bit-identical fuel over the window is a flatline."""
    frames = [_heli(float(i)) for i in range(61)]
    detections = DetectorSet({})
    detections.feed(frames)
    findings = detections.flatlines()
    assert [f.detector for _, f in findings] == ["fuel_flatline"]
    assert findings[0][1].measured["airborne_s"] == 60.0
    assert findings[0][1].measured["type"] == HELI_TYPE


def test_fuel_flatline_survives_a_landing_when_the_fuel_stays_identical():
    """The field excerpt: 42 s airborne, 30 s on the ground, 18 s airborne, same fuel."""
    frames = [_heli(float(t), in_air=(t <= 42 or t >= 72)) for t in range(91)]
    detections = DetectorSet({})
    detections.feed(frames)
    findings = detections.flatlines()
    assert [f.detector for _, f in findings] == ["fuel_flatline"]
    assert findings[0][1].measured["airborne_s"] == 30.0


def test_zero_speed_constant_fuel_is_a_frozen_ghost_not_a_flatline():
    """A unit frozen in place has lost its client; only a moving aircraft can flatline."""
    frames = [_heli(float(i), speed=0.0) for i in range(61)]
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []


def test_slow_moving_helicopter_with_constant_fuel_is_still_a_flatline():
    """A helicopter inching along (30 m/s) still moves far past the motion floor."""
    frames = [_heli(float(i), speed=30.0) for i in range(61)]
    detections = DetectorSet({})
    detections.feed(frames)
    assert [f.detector for _, f in detections.flatlines()] == ["fuel_flatline"]


def test_helicopter_taxiing_on_the_ground_is_never_a_flatline():
    frames = [_heli(float(i), in_air=False, speed=5.0) for i in range(61)]
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []


def test_grounded_last_sample_never_flags_a_constant_fuel_helicopter():
    frames = [_heli(float(i)) for i in range(61)]
    frames.append(_heli(61.0, in_air=False, speed=0.0))
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []


def test_ground_refuel_that_changes_the_level_breaks_the_flatline():
    """A ground refuel raises the fuel: the window is not constant, so nothing flags."""
    frames = [_heli(float(i), fuel=0.30) for i in range(40)]
    for i in range(40, 60):
        fuel = 0.30 + 0.30 * (i - 40) / 20.0
        frames.append(_heli(float(i), fuel=fuel, in_air=False, speed=0.0))
    frames += [_heli(float(i), fuel=0.60) for i in range(60, 101)]
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []

    # Once the refuel ages out of the window, stationary fuel in the air flags again.
    detections.feed([_heli(float(i), fuel=0.60) for i in range(101, 161)])
    assert [f.detector for _, f in detections.flatlines()] == ["fuel_flatline"]


def test_short_airborne_span_below_the_minimum_is_not_a_flatline():
    """55 s ground plus 5 s of air is below the 15 s airborne minimum."""
    frames = [_heli(float(t), in_air=(t >= 55), speed=30.0 if t >= 55 else 0.0)
              for t in range(61)]
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []


def test_low_speed_empty_glider_is_still_never_a_flatline():
    frames = [_heli(float(i), fuel=0.0, speed=20.0) for i in range(61)]
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []


# -- D-03 displacement ----------------------------------------------------------------------
def test_teleport_is_a_critical_finding():
    detections = DetectorSet()
    detections.feed([frame(t=0.0)])
    findings = detections.feed([frame(t=0.2, pos=(9000.0, 5000.0, 0.0))])
    assert [f.detector for _, f in findings] == ["displacement"]
    assert findings[0][1].severity == "critical"


def test_sampling_gap_is_never_a_displacement():
    """10 s without a sample (dead, spectating) and a 5 km move: no comparison across the gap."""
    detections = DetectorSet()
    detections.feed([frame(t=0.0, pos=(0.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0))])
    findings = detections.feed([frame(t=10.0, pos=(5000.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0))])
    assert findings == []
    assert len(detections.tracks["Pilot1"].frames) == 1


def test_gap_below_the_threshold_still_evaluates():
    detections = DetectorSet()
    detections.feed([frame(t=0.0, pos=(0.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0))])
    findings = detections.feed([frame(t=4.9, pos=(5000.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0))])
    assert [f.detector for _, f in findings] == ["displacement"]


def test_gap_threshold_comes_from_the_displacement_block():
    detections = DetectorSet({"displacement": {"max_gap_s": 20.0}})
    detections.feed([frame(t=0.0, pos=(0.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0))])
    findings = detections.feed([frame(t=10.0, pos=(5000.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0))])
    assert [f.detector for _, f in findings] == ["displacement"]


def test_life_jump_up_of_50_is_never_a_displacement():
    """same uid, life (absolute hit points) 50 -> 100: a repair or new airframe, not a jump."""
    detections = DetectorSet()
    detections.feed([frame(t=0.0, life=50.0, pos=(0.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0))])
    findings = detections.feed([frame(t=0.2, life=100.0, pos=(5000.0, 5000.0, 0.0),
                                    vel=(0.0, 0.0, 0.0))])
    assert findings == []
    assert len(detections.tracks["Pilot1"].frames) == 1


def test_life_unchanged_still_flags_a_displacement():
    detections = DetectorSet()
    detections.feed([frame(t=0.0, life=100.0, pos=(0.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0))])
    findings = detections.feed([frame(t=0.2, life=100.0, pos=(5000.0, 5000.0, 0.0),
                                    vel=(0.0, 0.0, 0.0))])
    assert [f.detector for _, f in findings] == ["displacement"]


def test_dead_airframe_alive_again_is_never_a_displacement():
    detections = DetectorSet()
    detections.feed([frame(t=0.0, life=0.0, pos=(0.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0))])
    findings = detections.feed([frame(t=0.2, life=90.0, pos=(5000.0, 5000.0, 0.0),
                                    vel=(0.0, 0.0, 0.0))])
    assert findings == []


def test_displacement_measured_carries_diagnostic_fields():
    detections = DetectorSet()
    detections.feed([frame(t=0.0, pos=(0.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0), uid=7)])
    findings = detections.feed([frame(t=0.2, pos=(9000.0, 5000.0, 0.0),
                                      vel=(250.0, 0.0, 0.0), uid=7)])
    measured = findings[0][1].measured
    assert set(measured) == {"moved_m", "dt_s", "speed_ms", "uid", "type", "prev_speed_ms"}
    assert measured["uid"] == 7
    assert measured["type"] == "FA-18C_hornet"
    assert measured["prev_speed_ms"] == 0.0
    assert measured["speed_ms"] == 250.0


def test_type_change_is_never_a_displacement():
    """same uid, another aircraft type: no geometry comparison across the swap."""
    detections = DetectorSet()
    detections.feed([frame(t=0.0, utype="FA-18C_hornet", pos=(0.0, 5000.0, 0.0),
                           vel=(0.0, 0.0, 0.0))])
    findings = detections.feed([frame(t=0.2, utype="F-16C_50", pos=(5000.0, 5000.0, 0.0),
                                     vel=(0.0, 0.0, 0.0))])
    assert findings == []
    assert len(detections.tracks["Pilot1"].frames) == 1


def test_reset_player_forgets_one_players_track():
    detections = DetectorSet()
    detections.feed([frame(t=0.0, name="Pilot1"), frame(t=0.2, name="Pilot2", pos=(50.0, 5000.0, 0.0))])
    detections.reset_player("Pilot1")
    assert "Pilot1" not in detections.tracks
    assert "Pilot2" in detections.tracks
    findings = detections.feed([frame(t=0.4, pos=(9000.0, 5000.0, 0.0))])
    assert findings == [], "the next frame after a reset is a fresh baseline"


def test_plausible_motion_is_silent():
    assert DetectorSet().feed(straight_run(count=12)) == []


def test_ground_jump_is_never_a_displacement():
    """A large move on the ground (taxi, apron, carrier deck) is not a displacement."""
    detections = DetectorSet()
    detections.feed([frame(t=0.0, pos=(0.0, 0.0, 0.0), vel=(0.0, 0.0, 0.0), in_air=False)])
    findings = detections.feed([frame(t=0.2, pos=(9000.0, 0.0, 0.0),
                                    vel=(0.0, 0.0, 0.0), in_air=False)])
    assert findings == []


def test_airborne_to_ground_jump_is_never_a_displacement():
    """An airborne previous frame and a ground current frame never compare geometry."""
    detections = DetectorSet()
    detections.feed([frame(t=0.0, pos=(0.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0))])
    findings = detections.feed([frame(t=0.2, pos=(9000.0, 5000.0, 0.0),
                                    vel=(0.0, 0.0, 0.0), in_air=False)])
    assert findings == []


def test_ground_to_airborne_jump_is_never_a_displacement():
    """A ground previous frame and an airborne current frame never compare geometry."""
    detections = DetectorSet()
    detections.feed([frame(t=0.0, pos=(0.0, 0.0, 0.0), vel=(0.0, 0.0, 0.0), in_air=False)])
    findings = detections.feed([frame(t=0.2, pos=(9000.0, 5000.0, 0.0),
                                    vel=(0.0, 0.0, 0.0))])
    assert findings == []


def test_same_jump_airborne_on_both_frames_still_flags():
    detections = DetectorSet()
    detections.feed([frame(t=0.0, pos=(0.0, 5000.0, 0.0), vel=(0.0, 0.0, 0.0))])
    findings = detections.feed([frame(t=0.2, pos=(9000.0, 5000.0, 0.0),
                                    vel=(0.0, 0.0, 0.0))])
    assert [f.detector for _, f in findings] == ["displacement"]


def test_first_airborne_frame_after_ground_does_not_flag_the_apron():
    """The first in-air frame after a ground frame is a baseline, not a jump from the apron."""
    detections = DetectorSet()
    detections.feed([frame(t=0.0, pos=(0.0, 0.0, 0.0), vel=(0.0, 0.0, 0.0), in_air=False)])
    findings = detections.feed([frame(t=0.2, pos=(9000.0, 5000.0, 0.0),
                                    vel=(0.0, 0.0, 0.0))])
    assert findings == []
    # the next airborne frame is compared with the first airborne frame, not with the ground one
    findings = detections.feed([frame(t=0.4, pos=(9050.0, 5000.0, 0.0),
                                    vel=(250.0, 0.0, 0.0))])
    assert findings == []


# -- D-03 displacement / D-02 envelope across uid -----------------------------------------
def test_high_g_run_inside_one_uid_still_raises_envelope_and_displacement():
    detections = DetectorSet({"envelope": {"window_s": 6.0, "cooldown_s": 30.0}})
    frames = turn_run(degrees_per_step=6.0)
    frames.append(frame(t=frames[-1].t + 0.2, pos=(9000.0, 5000.0, 0.0),
                       vel=frames[-1].vel, uid=1))
    findings = detections.feed(frames)
    assert {f.detector for _, f in findings} == {"envelope", "displacement"}


def test_uid_change_never_compares_geometry_across_aircraft():
    detections = DetectorSet({"envelope": {"window_s": 6.0, "cooldown_s": 30.0}})
    old = [frame(t=0.0, pos=(0.0, 5000.0, 0.0), vel=(250.0, 0.0, 0.0), uid=1)]
    new = [frame(t=10.0, pos=(5469.6, 0.0, 0.0), vel=(0.0, 0.0, 0.0), uid=2, in_air=False)]
    findings = detections.feed(old + new)
    assert findings == []
    assert len(detections.tracks["Pilot1"].frames) == 1


def test_uid_change_keeps_the_envelope_history_inside_the_new_aircraft():
    detections = DetectorSet({"envelope": {"window_s": 6.0, "cooldown_s": 30.0}})
    old = turn_run(degrees_per_step=6.0, count=3)          # two over-limit pairs, below 3
    new = [frame(t=20.0, pos=(9000.0, 5000.0, 0.0), vel=(0.0, 250.0, 0.0), uid=2)]
    findings = detections.feed(old + new)
    assert findings == []
    assert all(f.detector != "envelope" for _, f in findings)
    assert len(detections.tracks["Pilot1"].frames) == 1


# -- D-02 envelope --------------------------------------------------------------------------
def test_sustained_over_g_turn_is_a_critical_finding():
    detections = DetectorSet({"envelope": {"window_s": 6.0, "cooldown_s": 1.0}})
    findings = detections.feed(turn_run(degrees_per_step=6.0))
    assert {f.detector for _, f in findings} == {"envelope"}
    assert findings[0][1].severity == "critical"
    assert findings[0][1].measured["load_factor_g"] > 9.0 * 1.25


def test_gentle_turn_is_silent():
    detections = DetectorSet({"envelope": {"window_s": 6.0}})
    findings = [f for _, f in detections.feed(turn_run(degrees_per_step=2.0))]
    assert findings == []


def test_sustained_speed_above_the_envelope_is_a_critical_finding():
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    findings = detections.feed(speed_run(2400.0, count=3))
    assert len(findings) == 1
    _, finding = findings[0]
    assert finding.detector == "envelope"
    assert finding.severity == "critical"
    assert "2400.0 m/s" in finding.detail and "1100.0 m/s envelope limit" in finding.detail
    assert "3 samples in 3 s" in finding.detail
    assert finding.measured["speed_ms"] == 2400.0
    assert finding.measured["samples_over_limit"] == 3
    assert finding.measured["samples"] == 3
    assert finding.measured["type"] == "FA-18C_hornet"
    assert finding.expected["max_speed_ms"] == 1100.0
    assert finding.expected["assumed_airframe_limit_ms"] == 1100.0


def test_two_speed_samples_above_the_envelope_are_not_enough():
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    assert detections.feed(speed_run(2400.0, count=2)) == []


def test_speed_below_the_envelope_limit_is_silent():
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    assert detections.feed(speed_run(1000.0, count=5)) == []


def test_max_speed_zero_disables_the_speed_rule():
    detections = DetectorSet({"envelope": {"window_s": 3.0, "max_speed_ms": 0}})
    assert detections.feed(speed_run(2400.0, count=5)) == []


def test_ground_frames_above_the_speed_limit_are_silent():
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    assert detections.feed(speed_run(2400.0, count=5, in_air=False)) == []


def test_airframe_ny_max_lowers_the_g_limit_below_the_default():
    # 4 deg per 0.2 s at 250 m/s is about 8.9 g: above 6.0 * 1.25 = 7.5 g, below 9.0 * 1.25
    detections = DetectorSet({"envelope": {"window_s": 6.0, "cooldown_s": 30.0}})
    limits = {"FA-18C_hornet": {"NyMax": 6.0}}
    findings = detections.feed(turn_run(degrees_per_step=4.0), limits)
    envelope = [f for _, f in findings if f.detector == "envelope"]
    assert len(envelope) == 1
    assert envelope[0].expected["limit_source"] == "airframe"
    assert envelope[0].expected["airframe_limit_g"] == 6.0
    assert envelope[0].expected["limit_g"] == 7.5


def test_type_without_airframe_limits_falls_back_to_g_limit_default():
    detections = DetectorSet({"envelope": {"window_s": 6.0, "cooldown_s": 30.0}})
    findings = detections.feed(turn_run(degrees_per_step=4.0), {})
    assert [f for _, f in findings if f.detector == "envelope"] == []

    findings = detections.feed(turn_run(degrees_per_step=6.0), {})
    envelope = [f for _, f in findings if f.detector == "envelope"]
    assert envelope[0].expected["limit_source"] == "default"
    assert envelope[0].expected["airframe_limit_g"] is None


def test_airframe_speed_max_applies_the_speed_margin():
    limits = {"FA-18C_hornet": {"speedMax": 600.0}}
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    findings = detections.feed(speed_run(900.0, count=3), limits)
    envelope = [f for _, f in findings if f.detector == "envelope"]
    assert len(envelope) == 1
    assert envelope[0].severity == "statistical"
    assert envelope[0].expected["limit_source"] == "airframe"
    assert envelope[0].expected["airframe_limit_ms"] == 600.0
    assert envelope[0].expected["max_speed_ms"] == 750.0

    below = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    assert [f for _, f in below.feed(speed_run(740.0, count=5), limits)
            if f.detector == "envelope"] == []


def test_speed_uses_the_highest_of_the_airframe_speed_fields():
    limits = {"FA-18C_hornet": {"speedMax": 600.0, "speedMax0": 700.0, "speedMax10K": 650.0}}
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    findings = detections.feed(speed_run(1000.0, count=3), limits)
    envelope = [f for _, f in findings if f.detector == "envelope"]
    assert envelope[0].expected["airframe_limit_ms"] == 700.0
    assert envelope[0].expected["max_speed_ms"] == 700.0 * 1.25


def test_f16_speed_below_the_margin_is_silent_and_a_marginal_overspeed_is_statistical():
    limits = {"F-16C_50": {"speedMax": 588.9}}
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    below = detections.feed(speed_run(709.6, count=3, utype="F-16C_50"), limits)
    assert [f for _, f in below if f.detector == "envelope"] == []

    marginal = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    findings = marginal.feed(speed_run(750.0, count=3, utype="F-16C_50"), limits)
    envelope = [f for _, f in findings if f.detector == "envelope"]
    assert len(envelope) == 1
    assert envelope[0].severity == "statistical"
    assert envelope[0].detail.endswith(" (marginal)")
    assert envelope[0].expected["limit_source"] == "airframe"
    assert envelope[0].expected["airframe_limit_ms"] == 588.9
    assert envelope[0].expected["max_speed_ms"] == 588.9 * 1.25
    assert envelope[0].expected["gross_speed_ms"] == round(588.9 * 1.6, 1)


def test_f16_gross_overspeed_is_critical_on_the_first_finding():
    limits = {"F-16C_50": {"speedMax": 588.9}}
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    findings = detections.feed(speed_run(1300.0, count=3, utype="F-16C_50"), limits)
    envelope = [f for _, f in findings if f.detector == "envelope"]
    assert len(envelope) == 1
    assert envelope[0].severity == "critical"
    assert "(marginal)" not in envelope[0].detail


def test_dive_exemption_stops_below_gross_and_gross_counts_in_a_dive():
    limits = {"F-16C_50": {"speedMax": 588.9}}
    # 750 m/s descending at 30 m/s: over the 736.1 m/s margin limit but under gross (942.2),
    # so the dive exemption applies
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    assert [f for _, f in detections.feed(dive_speed_run(750.0, 30.0, count=3), limits)
            if f.detector == "envelope"] == []

    # 800 m/s while descending faster than dive_descent_ms: every sample is exempt
    diving = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0,
                                       "dive_descent_ms": 20.0}})
    assert [f for _, f in diving.feed(dive_speed_run(800.0, 30.0, count=3), limits)
            if f.detector == "envelope"] == []

    # 1000 m/s descending above gross (588.9 * 1.6 = 942.24): counts and is critical at once
    gross_dive = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0,
                                           "dive_descent_ms": 20.0}})
    findings = [f for _, f in gross_dive.feed(dive_speed_run(1000.0, 30.0, count=3), limits)
                if f.detector == "envelope"]
    assert len(findings) == 1
    assert findings[0].severity == "critical"
    assert findings[0].measured["dive_exempt_samples"] == 0
    assert findings[0].expected["gross_speed_ms"] == round(588.9 * 1.6, 1)

    # the same 800 m/s level still counts
    level = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0,
                                      "dive_descent_ms": 20.0}})
    findings = [f for _, f in level.feed(speed_run(800.0, count=3, utype="F-16C_50"), limits)
                if f.detector == "envelope"]
    assert len(findings) == 1
    assert findings[0].severity == "statistical"
    assert findings[0].measured["dive_exempt_samples"] == 0

    # dive_descent_ms 0 disables the exemption
    disabled = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0,
                                         "dive_descent_ms": 0.0}})
    findings = [f for _, f in disabled.feed(dive_speed_run(800.0, 30.0, count=3), limits)
                if f.detector == "envelope"]
    assert len(findings) == 1
    assert findings[0].severity == "statistical"


def test_f16_level_speed_below_margin_is_silent_and_above_margin_is_statistical():
    limits = {"F-16C_50": {"speedMax": 588.9}}
    # 600 m/s is below 588.9 * 1.25 = 736.125
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    assert [f for _, f in detections.feed(speed_run(600.0, count=3, utype="F-16C_50"), limits)
            if f.detector == "envelope"] == []

    # 750 m/s is above 736.125 and below gross 942.24
    above = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    findings = [f for _, f in above.feed(speed_run(750.0, count=3, utype="F-16C_50"), limits)
                if f.detector == "envelope"]
    assert len(findings) == 1
    assert findings[0].severity == "statistical"


def test_third_statistical_envelope_finding_escalates_to_critical():
    limits = {"F-16C_50": {"speedMax": 588.9}}
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    first = detections.feed(speed_run(750.0, count=3, start_t=0.0, utype="F-16C_50"), limits)
    second = detections.feed(speed_run(750.0, count=3, start_t=80.0, utype="F-16C_50"), limits)
    third = detections.feed(speed_run(750.0, count=3, start_t=160.0, utype="F-16C_50"), limits)
    assert [f.severity for _, f in first] == ["statistical"]
    assert [f.severity for _, f in second] == ["statistical"]
    _, finding = [item for item in third if item[1].detector == "envelope"][0]
    assert finding.severity == "critical"
    assert finding.detail.startswith("repeated 3x in this session: ")
    assert "speed 750.0 m/s above the 736.1 m/s envelope limit" in finding.detail


def test_escalation_counter_survives_reset_player_and_clears_on_disconnect():
    limits = {"F-16C_50": {"speedMax": 588.9}}
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    detections.feed(speed_run(750.0, count=3, start_t=0.0, utype="F-16C_50"), limits)
    detections.feed(speed_run(750.0, count=3, start_t=80.0, utype="F-16C_50"), limits)
    detections.reset_player("Pilot1")
    third = detections.feed(speed_run(750.0, count=3, start_t=160.0, utype="F-16C_50"), limits)
    assert [f.severity for _, f in third if f.detector == "envelope"] == ["critical"]

    cleared = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    cleared.feed(speed_run(750.0, count=3, start_t=0.0, utype="F-16C_50"), limits)
    cleared.feed(speed_run(750.0, count=3, start_t=80.0, utype="F-16C_50"), limits)
    cleared.clear_session("Pilot1")
    third = cleared.feed(speed_run(750.0, count=3, start_t=160.0, utype="F-16C_50"), limits)
    assert [f.severity for _, f in third if f.detector == "envelope"] == ["statistical"]


def test_type_without_airframe_speed_falls_back_to_max_speed_ms():
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    findings = detections.feed(speed_run(2400.0, count=3), {})
    envelope = [f for _, f in findings if f.detector == "envelope"]
    assert envelope[0].expected["limit_source"] == "default"
    assert envelope[0].expected["airframe_limit_ms"] is None
    assert envelope[0].expected["max_speed_ms"] == 1100.0


def test_max_speed_zero_disables_only_the_default_fallback():
    limits = {"FA-18C_hornet": {"speedMax": 600.0}}
    detections = DetectorSet({"envelope": {"window_s": 3.0, "max_speed_ms": 0}})
    findings = detections.feed(speed_run(900.0, count=3), limits)
    envelope = [f for _, f in findings if f.detector == "envelope"]
    assert len(envelope) == 1
    assert envelope[0].expected["limit_source"] == "airframe"

    no_limits = DetectorSet({"envelope": {"window_s": 3.0, "max_speed_ms": 0}})
    assert [f for _, f in no_limits.feed(speed_run(2400.0, count=5), {})
            if f.detector == "envelope"] == []


def test_speed_finding_respects_the_cooldown():
    detections = DetectorSet({"envelope": {"window_s": 3.0, "cooldown_s": 30.0}})
    first = detections.feed(speed_run(2400.0, count=3))
    second = detections.feed(speed_run(2400.0, count=5, start_t=0.6))
    assert len(first) == 1
    assert second == []


def test_mission_clock_reset_clears_the_track():
    detections = DetectorSet()
    detections.feed([frame(t=100.0)])
    detections.feed([frame(t=100.2, pos=(50.0, 5000.0, 0.0))])
    findings = detections.feed([frame(t=1.0)])
    assert findings == []
    assert len(detections.tracks["Pilot1"].frames) == 1


# -- D-05 / D-06 weapons --------------------------------------------------------------------
def test_gun_hit_beyond_range_is_critical():
    ledger = ShotLedger()
    findings = ledger.check_hit(t=10.0, shooter="Pilot1", weapon="Gun", distance=15000.0)
    assert [f.detector for f in findings] == ["gun_range"]


def test_gun_hit_in_range_is_silent():
    ledger = ShotLedger()
    assert ledger.check_hit(t=10.0, shooter="Pilot1", weapon="Gun", distance=3000.0) == []


def test_missile_hit_with_launch_is_silent():
    ledger = ShotLedger()
    ledger.record_shot(t=10.0, shooter="Pilot1", weapon="AIM-120C")
    assert ledger.check_hit(t=25.0, shooter="Pilot1", weapon="AIM-120C", distance=20000.0) == []


def test_missile_hit_without_launch_is_critical():
    ledger = ShotLedger()
    findings = ledger.check_hit(t=25.0, shooter="Pilot1", weapon="AIM-120C", distance=20000.0)
    assert [f.detector for f in findings] == ["hit_without_shot"]
    assert findings[0].severity == "critical"


def test_shot_five_minutes_before_the_hit_still_clears_it():
    ledger = ShotLedger()
    ledger.record_shot(t=10.0, shooter="Pilot1", weapon="AIM-54C")
    assert ledger.check_hit(t=310.0, shooter="Pilot1", weapon="AIM-54C", distance=20000.0) == []


def test_any_prior_shot_weapon_name_clears_the_hit():
    ledger = ShotLedger()
    ledger.record_shot(t=10.0, shooter="Pilot1", weapon="AIM-120C")
    assert ledger.check_hit(t=20.0, shooter="Pilot1", weapon="AIM-9X", distance=1000.0) == []


def test_one_shot_authorises_many_hits_of_any_weapon():
    ledger = ShotLedger()
    ledger.record_shot(t=10.0, shooter="Pilot1", weapon="AIM-120C")
    for hit_time in (12.0, 18.0, 24.0, 30.0):
        assert ledger.check_hit(t=hit_time, shooter="Pilot1", weapon="AIM-120C",
                                distance=20000.0) == []
    assert ledger.check_hit(t=31.0, shooter="Pilot1", weapon="AIM-9X", distance=20000.0) == []


def test_far_gun_hit_beyond_the_fallback_sanity_bound_is_ignored():
    ledger = ShotLedger({"gun_range": {"max_range_m": 10000.0}})
    assert ledger.check_hit(t=10.0, shooter="Pilot1", weapon="Gun", distance=45000.0) == []
    findings = ledger.check_hit(t=10.0, shooter="Pilot1", weapon="Gun", distance=12000.0)
    assert [f.detector for f in findings] == ["gun_range"]


# -- D-01 (flatline half): engine-out awareness --------------------------------------------
ENGINE_UID = 4242


def _constant_run(start: float, count: int = 301, fuel: float = 0.30,
                  uid: int = ENGINE_UID) -> list[Frame]:
    """Constant residual fuel above the glide floor at 5 Hz from mission time *start*."""
    frames = []
    for index in range(count):
        t = round(start + index * 0.2, 3)
        frames.append(frame(t=t, fuel=fuel, pos=(250.0 * t, 5000.0, 0.0), uid=uid))
    return frames


def test_engine_out_in_air_suppresses_a_residual_fuel_flatline():
    """A flamed-out jet gliding on 30 % trapped fuel must not flag, and must not escalate."""
    detections = DetectorSet({})
    detections.engine_shutdown(ENGINE_UID, 10.0)
    detections.feed(_constant_run(0.0))
    for _ in range(4):
        assert detections.flatlines() == []


def test_relight_needs_a_fresh_full_window_before_the_flatline_fires():
    detections = DetectorSet({})
    detections.engine_shutdown(ENGINE_UID, 10.0)
    detections.feed(_constant_run(0.0))                      # 0..60 s glide
    assert detections.flatlines() == []
    detections.engine_startup(ENGINE_UID, 60.0)
    # 60.2..90 s still has glide frames inside its 60 s window: skipped
    detections.feed(_constant_run(60.2, count=150))
    assert detections.flatlines() == []
    # a full window entirely after the relight flags again
    detections.feed(_constant_run(90.4, count=302))
    findings = detections.flatlines()
    assert [f.detector for _, f in findings] == ["fuel_flatline"]
    assert findings[0][1].measured["engine_out"] is False


def test_multi_engine_one_shutdown_marks_out_and_any_startup_clears_it():
    detections = DetectorSet({})
    detections.engine_shutdown(ENGINE_UID, 10.0)
    detections.engine_shutdown(ENGINE_UID, 12.0)   # second engine: folded into the open span
    assert detections._engine_glide[ENGINE_UID] == [(10.0, None)]
    detections.feed(_constant_run(0.0))
    assert detections.flatlines() == []
    detections.engine_startup(ENGINE_UID, 60.0)    # one engine relit: the out state clears
    assert detections._engine_glide[ENGINE_UID] == [(10.0, 60.0)]
    detections.feed(_constant_run(60.2, count=301))
    assert [f.detector for _, f in detections.flatlines()] == ["fuel_flatline"]


def test_a_repeated_shutdown_after_relight_opens_a_second_span():
    detections = DetectorSet({})
    detections.engine_shutdown(ENGINE_UID, 10.0)
    detections.engine_startup(ENGINE_UID, 20.0)
    detections.engine_shutdown(ENGINE_UID, 30.0)
    assert detections._engine_glide[ENGINE_UID] == [(10.0, 20.0), (30.0, None)]
    detections.feed(_constant_run(0.0))
    assert detections.flatlines() == []


def test_uid_change_clears_engine_out():
    """A respawn or slot change is a new aircraft whose engines are running again."""
    detections = DetectorSet({})
    detections.engine_shutdown(ENGINE_UID, 10.0)
    detections.feed(_constant_run(0.0, count=10, uid=ENGINE_UID))
    detections.feed(_constant_run(2.0, uid=ENGINE_UID + 1))
    assert ENGINE_UID not in detections._engine_glide
    assert [f.detector for _, f in detections.flatlines()] == ["fuel_flatline"]


def test_mission_reset_clears_engine_out():
    detections = DetectorSet({})
    detections.engine_shutdown(ENGINE_UID, 10.0)
    detections.feed(_constant_run(0.0))
    assert detections.flatlines() == []
    detections.reset()
    assert detections._engine_glide == {}
    detections.feed(_constant_run(0.0))
    assert [f.detector for _, f in detections.flatlines()] == ["fuel_flatline"]


def test_constant_fuel_without_engine_events_still_flags_fixed_wing_and_helicopter():
    fixed_wing = DetectorSet({})
    fixed_wing.feed(_constant_run(0.0, uid=11))
    findings = fixed_wing.flatlines()
    assert [f.detector for _, f in findings] == ["fuel_flatline"]
    assert findings[0][1].measured["engine_out"] is False
    helicopter = DetectorSet({})
    helicopter.feed([_heli(float(i)) for i in range(61)])
    assert [f.detector for _, f in helicopter.flatlines()] == ["fuel_flatline"]


def test_engine_out_does_not_suppress_a_fuel_rise_finding():
    detections = DetectorSet({})
    detections.engine_shutdown(ENGINE_UID, 0.0)
    frames = [frame(t=round(i * 0.2, 3), fuel=0.50 if i * 0.2 < 0.4 else 0.55,
                    pos=(250.0 * i * 0.2, 5000.0, 0.0), uid=ENGINE_UID)
              for i in range(60)]
    findings = detections.feed(frames)
    assert [f.detector for _, f in findings] == ["fuel"]
