"""Pins for the long-window fuel no-burn rule of the fuel_flatline detector.

A sawtooth that drops a sub-floor amount and is topped straight back up never moves the
level by more than the gauge-noise floor and is never exactly constant, so it evades both
the fuel rise check and the 60 s flatline. The long-window rule requires a real decrease
from the running peak over five minutes of flight.
"""
from __future__ import annotations

import importlib.util
import sys

from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "plugins" / "anticheat" / "detectors.py"


def _load_detectors():
    spec = importlib.util.spec_from_file_location("anticheat_detectors_fuel_burn", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


detectors = _load_detectors()
Frame = detectors.Frame
DetectorSet = detectors.DetectorSet

WINDOW_S = detectors.SCAN_DEFAULTS["fuel_burn_window_s"]
BURN_FLOOR = detectors.SCAN_DEFAULTS["fuel_burn_floor"]
DT = 0.2

# Long enough to cover the full 300 s window at 5 Hz.
LONG_COUNT = int(round(WINDOW_S / DT)) + 1


def frame(t: float, fuel: float, *, in_air: bool = True, on_tanker: bool = False,
          pos=(0.0, 5000.0, 0.0), name: str = "Pilot1", utype: str = "FA-18C_hornet",
          uid: int = 1) -> Frame:
    return Frame(t=t, name=name, type=utype, fuel=fuel, life=1.0, pos=pos,
                 vel=(250.0, 0.0, 0.0), uid=uid, in_air=in_air, on_tanker=on_tanker)


def flying(count: int, fuel_at, *, start: float = 0.0, **kwargs) -> list[Frame]:
    """Airborne frames advancing 250 m/s, fuel from ``fuel_at(i)``."""
    frames = []
    for i in range(count):
        t = round(start + i * DT, 3)
        frames.append(frame(t, fuel_at(i), pos=(250.0 * t, 5000.0, 0.0), **kwargs))
    return frames


def sawtooth(high: float = 0.5, step: float = 0.001, count: int = LONG_COUNT):
    """Fuel dropping ``step`` and topped straight back up every sample."""
    return flying(count, lambda i: high if i % 2 == 0 else high - step)


def flatline_findings(detections: DetectorSet):
    return [f for _, f in detections.flatlines()]


def run_flatlines(frames, detectors_config=None):
    detections = DetectorSet(detectors_config or {})
    detections.feed(frames)
    return flatline_findings(detections)


# --------------------------------------------------------------- the sawtooth cheat

def test_sawtooth_top_up_over_five_minutes_is_a_finding():
    detections = DetectorSet({})
    feed_findings = detections.feed(sawtooth())
    assert [f.detector for _, f in feed_findings] == [], \
        "the sub-floor sawtooth is not a fuel rise"
    findings = detections.flatlines()
    assert len(findings) == 1
    finding = findings[0][1]
    assert finding.detector == "fuel_flatline"
    assert finding.severity == "statistical"
    assert "did not decrease" in finding.detail
    assert "300 s" in finding.detail
    assert finding.measured["max_drop"] < BURN_FLOOR
    assert finding.expected["window_s"] == WINDOW_S


def test_sawtooth_drop_at_or_above_the_burn_floor_is_not_a_no_burn_finding():
    """The no-burn rule is a floor on the decrease, not on the sawtooth amplitude."""
    findings = run_flatlines(sawtooth(step=0.006))
    assert all("did not decrease" not in f.detail for f in findings)


def test_exact_constant_fuel_still_reports_the_short_flatline_first():
    """The 60 s flatline keeps its own detail; the long rule does not duplicate it."""
    findings = run_flatlines(flying(LONG_COUNT, lambda i: 0.5))
    assert [f.detector for f in findings] == ["fuel_flatline"]
    assert "fuel constant at" in findings[0].detail


# --------------------------------------------------------------- real flight burns

def test_real_flight_burn_is_silent():
    """A normal fighter burn loses well over 0.5 % of capacity in five minutes."""
    frames = flying(LONG_COUNT, lambda i: 0.80 - 0.0005 * i)
    detections = DetectorSet({})
    assert detections.feed(frames) == []
    assert detections.flatlines() == []


def test_small_but_real_burn_above_the_threshold_is_silent():
    """A continuous 0.006 burn over the window clears the 0.005 burn floor."""
    step = (BURN_FLOOR + 0.001) / LONG_COUNT
    frames = flying(LONG_COUNT, lambda i: 0.50 - step * i)
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []


def test_burn_from_the_peak_not_only_the_window_edges_counts():
    """Fuel held level then burned still counts as a decrease."""
    frames = flying(LONG_COUNT, lambda i: 0.60 if i < 1000 else 0.60 - 0.001 * (i - 1000))
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []


# --------------------------------------------------------------- suppressions

def test_short_window_below_five_minutes_is_silent():
    frames = sawtooth(count=LONG_COUNT - 6)  # 298.8 s span
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []


def test_tanker_contact_anywhere_in_the_window_suppresses_it():
    frames = flying(LONG_COUNT, lambda i: 0.5 if i % 2 == 0 else 0.499,
                    on_tanker=False)
    frames = [frame(f.t, f.fuel, on_tanker=(1000 <= i <= 1010), pos=f.pos)
              for i, f in enumerate(frames)]
    detections = DetectorSet({})
    detections.feed(frames)
    assert detections.flatlines() == []


def test_grounded_anywhere_in_the_window_suppresses_it():
    frames = sawtooth()
    grounded = [f if i != 1000 else frame(f.t, f.fuel, in_air=False, pos=f.pos)
                for i, f in enumerate(frames)]
    detections = DetectorSet({})
    detections.feed(grounded)
    assert detections.flatlines() == []


def test_takeoff_needs_a_full_airborne_window_after_the_ground_samples():
    """Two minutes parked then three minutes of flight: the ground is still in the window."""
    parked = [frame(round(i * DT, 3), 0.5, in_air=False) for i in range(600)]
    air = flying(900, lambda i: 0.5 if i % 2 == 0 else 0.499, start=120.0)
    detections = DetectorSet({})
    detections.feed(parked + air)
    assert detections.flatlines() == []
    # five minutes after takeoff the parked frames have aged out and the rule fires
    detections.feed(flying(LONG_COUNT - 900, lambda i: 0.5 if i % 2 == 0 else 0.499,
                           start=round(120.0 + 900 * DT, 3)))
    assert [f.detector for f in flatline_findings(detections)] == ["fuel_flatline"]


def test_engine_out_anywhere_in_the_window_suppresses_it():
    detections = DetectorSet({})
    detections.engine_shutdown(1, 100.0)
    detections.feed(sawtooth())
    assert detections.flatlines() == []


def test_refuel_event_in_the_window_suppresses_it():
    detections = DetectorSet({})
    frames = sawtooth()
    detections.feed(frames)
    detections.refuel_player("Pilot1", 420.0)
    detections.feed([frame(round(frames[-1].t + DT, 3), 0.5)])
    assert detections.flatlines() == []


def test_glide_floor_residual_fuel_sawtooth_is_silent():
    """A flamed-out jet gliding on residual fuel below 5 % is legal."""
    findings = run_flatlines(sawtooth(high=0.04, step=0.001))
    assert findings == []


def test_frozen_ghost_sawtooth_is_silent():
    """A unit with no client cannot burn fuel; it must not be accused by this rule."""
    frames = [frame(round(i * DT, 3), 0.5 if i % 2 == 0 else 0.499, pos=(100.0, 5000.0, 0.0))
              for i in range(LONG_COUNT)]
    findings = run_flatlines(frames)
    assert findings == []


def test_disabled_fuel_flatline_detector_still_silences_the_long_rule():
    findings = run_flatlines(sawtooth(), {"fuel_flatline": {"enabled": False}})
    assert findings == []


def test_fresh_track_after_reset_never_fires_before_a_full_window():
    detections = DetectorSet({})
    detections.feed(sawtooth())
    assert detections.flatlines()
    detections.reset_player("Pilot1")
    detections.feed(sawtooth(count=LONG_COUNT - 6))
    assert detections.flatlines() == []


# --------------------------------------------------------------- existing fuel rules

def test_real_in_air_rise_over_one_percent_still_fires():
    frames = flying(600, lambda i: 0.50 if i < 2 else 0.55)
    findings = DetectorSet({}).feed(frames)
    assert [f.detector for _, f in findings] == ["fuel"]


def test_mig_gauge_step_stays_quiet_over_five_minutes():
    frames = flying(LONG_COUNT, lambda i: 0.5 if i < 2 else 0.5005, utype="MiG-29S")
    detections = DetectorSet({})
    assert detections.feed(frames) == []
    findings = flatline_findings(detections)
    # constant fuel is a flatline, never a rise or a no-burn finding
    assert all("did not decrease" not in f.detail for f in findings)
