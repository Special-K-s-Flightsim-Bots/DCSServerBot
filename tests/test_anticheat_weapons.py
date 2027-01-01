"""Pins for the unlimited-weapons detector (ammo snapshots + S_EVENT_SHOT)."""
from __future__ import annotations

from plugins.anticheat.detectors import ShotLedger, WeaponWatch

AIM9X = {"typeName": "weapons.missiles.AIM_9X", "category": 4, "count": 2}
AIM120 = {"typeName": "weapons.missiles.AIM_120C", "category": 4, "count": 4}
SHELLS = {"typeName": "weapons.shells.M61_20_HE", "category": 0, "count": 2}


def ground(watch: WeaponWatch, entries, *, t: float = 0.0, player: str = "Pilot",
           uid: int = 11) -> list:
    return watch.ammo_snapshot(t, player, uid, False, entries)


def airborne(watch: WeaponWatch, entries, *, t: float = 0.0, player: str = "Pilot",
             uid: int = 11, aircraft_type: str = "FA-18C_hornet") -> list:
    return watch.ammo_snapshot(t, player, uid, True, entries, aircraft_type)


def test_three_shots_beyond_two_carried_raise_one_finding():
    watch = WeaponWatch({})
    assert ground(watch, [AIM9X]) == []
    assert watch.record_shot(1.0, "Pilot", "weapons.missiles.AIM_9X") == []
    assert watch.record_shot(2.0, "Pilot", "weapons.missiles.AIM_9X") == []
    findings = watch.record_shot(3.0, "Pilot", "weapons.missiles.AIM_9X")
    assert len(findings) == 1
    finding = findings[0]
    assert finding.detector == "unlimited_weapons"
    assert finding.severity == "critical"
    assert finding.detail == "fired 3 rounds of weapons.missiles.AIM_9X; loadout held 2"
    assert finding.measured == {
        "weapon": "weapons.missiles.AIM_9X", "shots": 3, "carried": 2,
        "carried_by_weapon": {"weapons.missiles.AIM_9X": 2},
        "baseline_entries": [{"weapon": "weapons.missiles.AIM_9X", "count": 2}],
    }
    assert finding.expected == {"max_shots": 2}


def test_two_shots_within_the_loadout_are_silent():
    watch = WeaponWatch({})
    ground(watch, [AIM9X])
    assert watch.record_shot(1.0, "Pilot", "weapons.missiles.AIM_9X") == []
    assert watch.record_shot(2.0, "Pilot", "weapons.missiles.AIM_9X") == []


def test_six_shots_inside_cooldown_still_raise_one_finding():
    watch = WeaponWatch({})
    ground(watch, [AIM9X])
    fired = []
    for index in range(6):
        fired.extend(watch.record_shot(1.0 + index, "Pilot", "weapons.missiles.AIM_9X"))
    assert len(fired) == 1
    assert fired[0].measured["shots"] == 3


def test_ground_rearm_clears_shot_counters_and_rebaselines():
    watch = WeaponWatch({})
    ground(watch, [AIM9X])
    watch.record_shot(1.0, "Pilot", "weapons.missiles.AIM_9X")
    watch.record_shot(2.0, "Pilot", "weapons.missiles.AIM_9X")
    ground(watch, [AIM9X], t=40.0)
    assert watch.record_shot(41.0, "Pilot", "weapons.missiles.AIM_9X") == []
    assert watch.record_shot(42.0, "Pilot", "weapons.missiles.AIM_9X") == []
    findings = watch.record_shot(43.0, "Pilot", "weapons.missiles.AIM_9X")
    assert len(findings) == 1

    ground(watch, [AIM120], t=80.0)
    # the new baseline has no AIM-9X anymore: the first shot exceeds the absent loadout
    findings = watch.record_shot(81.0, "Pilot", "weapons.missiles.AIM_9X")
    assert len(findings) == 1
    assert findings[0].measured == {
        "weapon": "weapons.missiles.AIM_9X", "shots": 1, "carried": 0,
        "carried_by_weapon": {},
        "baseline_entries": [{"weapon": "weapons.missiles.AIM_120C", "count": 4}],
    }


def test_in_air_count_rise_is_a_critical_finding():
    watch = WeaponWatch({})
    ground(watch, [AIM9X])
    airborne(watch, [AIM9X], t=2.0)  # the takeoff baseline
    risen = dict(AIM9X, count=3)
    findings = airborne(watch, [risen], t=25.0)
    assert len(findings) == 1
    finding = findings[0]
    assert finding.detector == "unlimited_weapons"
    assert finding.severity == "critical"
    assert finding.detail == "ammo count of weapons.missiles.AIM_9X rose from 2 to 3 in the air"
    assert finding.measured == {
        "weapon": "weapons.missiles.AIM_9X", "count": 3, "baseline": 2,
        "type": "FA-18C_hornet",
        "carried_by_weapon": {"weapons.missiles.AIM_9X": 2},
        "baseline_entries": [{"weapon": "weapons.missiles.AIM_9X", "count": 2}],
    }
    assert finding.expected == {"max_count": 2}


def test_rearm_before_takeoff_is_the_takeoff_baseline_not_a_rise():
    watch = WeaponWatch({})
    assert ground(watch, [AIM9X], t=0.0) == []
    # rearmed on the ground (AIM-120C: 0 -> 2) and airborne before the next ground sample
    assert airborne(watch, [AIM9X, dict(AIM120, count=2)], t=3.0) == []
    findings = airborne(watch, [AIM9X, dict(AIM120, count=3)], t=20.0)
    assert len(findings) == 1
    assert findings[0].detail == (
        "ammo count of weapons.missiles.AIM_120C rose from 2 to 3 in the air")


def test_air_start_empty_first_snapshot_adopts_the_loadout_populated_during_warmup():
    watch = WeaponWatch({})
    assert airborne(watch, [], t=1.0) == []  # first snapshot: baseline {}
    # DCS populates the loadout 2 s later, inside the warmup: adopted as the baseline
    assert airborne(watch, [dict(AIM120, count=2)], t=3.0) == []
    assert watch.players["Pilot"].baseline == {"weapons.missiles.AIM_120C": 2}
    # the same count after the warmup is not a rise
    assert airborne(watch, [dict(AIM120, count=2)], t=12.0) == []
    # a genuine rise after the warmup still flags against the adopted baseline
    findings = airborne(watch, [dict(AIM120, count=3)], t=20.0)
    assert len(findings) == 1
    assert findings[0].detail == (
        "ammo count of weapons.missiles.AIM_120C rose from 2 to 3 in the air")


def test_warmup_zero_flags_an_air_start_rise_immediately():
    watch = WeaponWatch({"unlimited_weapons": {"warmup_s": 0}})
    assert airborne(watch, [], t=1.0) == []
    findings = airborne(watch, [dict(AIM120, count=2)], t=3.0)
    assert len(findings) == 1
    assert findings[0].detail == (
        "ammo count of weapons.missiles.AIM_120C rose from 0 to 2 in the air")


def test_in_air_count_never_rebaselines_after_the_first_snapshot():
    watch = WeaponWatch({})
    # the first in-air snapshot is the baseline and never moves again
    assert airborne(watch, [AIM9X], t=1.0) == []
    findings = airborne(watch, [dict(AIM9X, count=3)], t=12.0)
    assert len(findings) == 1
    findings = airborne(watch, [dict(AIM9X, count=3)], t=100.0)
    assert len(findings) == 1


def test_uid_change_resets_the_baseline_and_counters():
    watch = WeaponWatch({})
    ground(watch, [AIM9X], uid=11)
    watch.record_shot(1.0, "Pilot", "weapons.missiles.AIM_9X")
    watch.record_shot(2.0, "Pilot", "weapons.missiles.AIM_9X")
    # uid 12 is another aircraft: its first snapshot is a fresh baseline, the two shots of
    # the old aircraft do not count against it
    assert airborne(watch, [AIM9X], t=3.0, uid=12) == []
    assert watch.record_shot(14.0, "Pilot", "weapons.missiles.AIM_9X") == []
    assert watch.record_shot(15.0, "Pilot", "weapons.missiles.AIM_9X") == []
    findings = watch.record_shot(16.0, "Pilot", "weapons.missiles.AIM_9X")
    assert len(findings) == 1


def test_air_start_shots_during_warmup_are_checked_once_the_baseline_is_known():
    watch = WeaponWatch({})
    assert airborne(watch, [AIM9X], t=1.0) == []
    # shots inside the warmup are counted but not judged against the still-adopted baseline
    assert watch.record_shot(2.0, "Pilot", "weapons.missiles.AIM_9X") == []
    assert watch.record_shot(3.0, "Pilot", "weapons.missiles.AIM_9X") == []
    assert watch.record_shot(4.0, "Pilot", "weapons.missiles.AIM_9X") == []
    findings = airborne(watch, [dict(AIM9X, count=0)], t=12.0)
    assert len(findings) == 1
    finding = findings[0]
    assert finding.detector == "unlimited_weapons"
    assert finding.severity == "critical"
    assert finding.detail == "fired 3 rounds of weapons.missiles.AIM_9X; loadout held 2"
    assert finding.measured == {
        "weapon": "weapons.missiles.AIM_9X", "shots": 3, "carried": 2,
        "carried_by_weapon": {"weapons.missiles.AIM_9X": 2},
        "baseline_entries": [{"weapon": "weapons.missiles.AIM_9X", "count": 2}],
    }
    assert finding.expected == {"max_shots": 2}


def test_air_start_two_shots_within_the_loadout_are_silent():
    watch = WeaponWatch({})
    assert airborne(watch, [AIM9X], t=1.0) == []
    assert watch.record_shot(2.0, "Pilot", "weapons.missiles.AIM_9X") == []
    assert watch.record_shot(3.0, "Pilot", "weapons.missiles.AIM_9X") == []


def test_air_start_baseline_still_catches_an_in_air_count_rise():
    watch = WeaponWatch({})
    assert airborne(watch, [AIM9X], t=1.0) == []
    findings = airborne(watch, [dict(AIM9X, count=3)], t=12.0)
    assert len(findings) == 1
    assert findings[0].detail == "ammo count of weapons.missiles.AIM_9X rose from 2 to 3 in the air"


def test_legacy_delta_payload_after_an_airborne_baseline_is_not_a_rise():
    watch = WeaponWatch({"unlimited_weapons": {"warmup_s": 0}})
    assert airborne(watch, [AIM9X, AIM120], t=1.0) == []
    # a legacy delta payload lists only one of the two weapons, at the baseline count
    assert airborne(watch, [AIM9X], t=3.0) == []
    # the next full list still matches the untouched baseline
    assert airborne(watch, [AIM9X, AIM120], t=5.0) == []


def test_ground_snapshot_after_an_air_start_rebaselines_and_clears_counters():
    watch = WeaponWatch({})
    assert airborne(watch, [AIM9X], t=1.0) == []
    assert watch.record_shot(2.0, "Pilot", "weapons.missiles.AIM_9X") == []
    assert watch.record_shot(3.0, "Pilot", "weapons.missiles.AIM_9X") == []
    assert ground(watch, [AIM9X], t=40.0) == []
    assert watch.record_shot(41.0, "Pilot", "weapons.missiles.AIM_9X") == []
    assert watch.record_shot(42.0, "Pilot", "weapons.missiles.AIM_9X") == []
    findings = watch.record_shot(43.0, "Pilot", "weapons.missiles.AIM_9X")
    assert len(findings) == 1


def test_weapon_name_variants_match_the_baseline():
    watch = WeaponWatch({})
    ground(watch, [AIM9X])
    assert watch.record_shot(1.0, "Pilot", "AIM-9X") == []
    assert watch.record_shot(2.0, "Pilot", "aim-9x") == []
    findings = watch.record_shot(3.0, "Pilot", "AIM-9X")
    assert len(findings) == 1
    assert findings[0].measured["shots"] == 3
    assert findings[0].measured["carried"] == 2


def test_gun_shots_count_against_the_shell_bucket():
    watch = WeaponWatch({})
    ground(watch, [SHELLS, AIM9X])
    assert watch.record_shot(1.0, "Pilot", "Gun") == []
    assert watch.record_shot(2.0, "Pilot", "Gun") == []
    findings = watch.record_shot(3.0, "Pilot", "Gun")
    assert len(findings) == 1
    assert findings[0].detail == "fired 3 rounds of Gun; loadout held 2"
    assert findings[0].expected == {"max_shots": 2}


def test_gun_shots_are_skipped_when_the_baseline_has_no_shells():
    watch = WeaponWatch({})
    ground(watch, [AIM9X])
    for index in range(10):
        assert watch.record_shot(1.0 + index, "Pilot", "Gun") == []


def test_no_baseline_means_shot_events_are_silent():
    watch = WeaponWatch({})
    for index in range(5):
        assert watch.record_shot(1.0 + index, "Pilot", "AIM-120C") == []


def test_detector_cooldown_comes_from_its_block():
    watch = WeaponWatch({"unlimited_weapons": {"cooldown_s": 10.0}})
    ground(watch, [AIM9X])
    assert len(watch.record_shot(1.0, "Pilot", "weapons.missiles.AIM_9X")) == 0
    assert len(watch.record_shot(2.0, "Pilot", "weapons.missiles.AIM_9X")) == 0
    assert len(watch.record_shot(3.0, "Pilot", "weapons.missiles.AIM_9X")) == 1
    assert watch.record_shot(10.0, "Pilot", "weapons.missiles.AIM_9X") == []
    assert len(watch.record_shot(20.0, "Pilot", "weapons.missiles.AIM_9X")) == 1


def test_disabled_detector_is_silent():
    watch = WeaponWatch({"unlimited_weapons": {"enabled": False}})
    ground(watch, [AIM9X])
    assert airborne(watch, [dict(AIM9X, count=5)], t=1.0) == []
    for index in range(5):
        assert watch.record_shot(2.0 + index, "Pilot", "weapons.missiles.AIM_9X") == []


# ------------------------------------------------- zero gun-shell baseline is uninitialized

ZERO_SHELLS = dict(SHELLS, count=0)
ARMED_SHELLS = dict(SHELLS, count=586)


def test_air_start_zero_gun_shells_then_armed_is_not_a_rise():
    watch = WeaponWatch({})
    assert airborne(watch, [ZERO_SHELLS], t=1.0) == []
    # DCS arms the gun after the first snapshot: the baseline is established silently
    assert airborne(watch, [ARMED_SHELLS], t=12.0) == []
    assert watch.players["Pilot"].baseline == {"weapons.shells.M61_20_HE": 586}
    assert watch.players["Pilot"].baseline_gun == 586
    assert watch.players["Pilot"].gun_unknown == set()
    findings = airborne(watch, [dict(SHELLS, count=1200)], t=20.0)
    assert len(findings) == 1
    assert findings[0].detail == (
        "ammo count of weapons.shells.M61_20_HE rose from 586 to 1200 in the air")
    assert findings[0].measured["baseline"] == 586


def test_air_start_missing_gun_shells_then_armed_is_not_a_rise():
    watch = WeaponWatch({})
    assert airborne(watch, [AIM9X], t=1.0) == []
    assert airborne(watch, [AIM9X, ARMED_SHELLS], t=12.0) == []
    assert watch.players["Pilot"].baseline["weapons.shells.M61_20_HE"] == 586
    assert watch.players["Pilot"].baseline_gun == 586
    findings = airborne(watch, [AIM9X, dict(SHELLS, count=1200)], t=20.0)
    assert len(findings) == 1
    assert findings[0].detail == (
        "ammo count of weapons.shells.M61_20_HE rose from 586 to 1200 in the air")


def test_zero_gun_baseline_suppresses_gun_shots_until_the_gun_is_armed():
    watch = WeaponWatch({})
    assert airborne(watch, [ZERO_SHELLS], t=1.0) == []
    for index in range(5):
        assert watch.record_shot(2.0 + index, "Pilot", "Gun") == []
    assert airborne(watch, [ARMED_SHELLS], t=12.0) == []
    for index in range(586):
        assert watch.record_shot(13.0 + index, "Pilot", "Gun") == []
    findings = watch.record_shot(700.0, "Pilot", "Gun")
    assert len(findings) == 1
    assert findings[0].measured == {
        "weapon": "Gun", "shots": 587, "carried": 586,
        "carried_by_weapon": {"Gun": 586},
        "baseline_entries": [{"weapon": "weapons.shells.M61_20_HE", "count": 586}],
    }


def test_ground_to_air_rebaseline_with_armed_gun_still_flags_a_rise():
    watch = WeaponWatch({})
    assert ground(watch, [ARMED_SHELLS], t=0.0) == []
    assert airborne(watch, [ARMED_SHELLS], t=3.0) == []  # the takeoff baseline
    findings = airborne(watch, [dict(SHELLS, count=800)], t=20.0)
    assert len(findings) == 1
    assert findings[0].detail == (
        "ammo count of weapons.shells.M61_20_HE rose from 586 to 800 in the air")


def test_zero_baseline_for_a_missile_still_flags_a_rise():
    watch = WeaponWatch({})
    assert airborne(watch, [AIM9X, dict(AIM120, count=0)], t=1.0) == []
    findings = airborne(watch, [AIM9X, dict(AIM120, count=2)], t=12.0)
    assert len(findings) == 1
    assert findings[0].detail == (
        "ammo count of weapons.missiles.AIM_120C rose from 0 to 2 in the air")


def test_ground_rebaseline_clears_the_gun_unknown_state():
    watch = WeaponWatch({})
    assert airborne(watch, [ZERO_SHELLS], t=1.0) == []
    assert watch.players["Pilot"].gun_unknown == {"weapons.shells.M61_20_HE"}
    assert ground(watch, [ARMED_SHELLS], t=2.0) == []
    assert watch.players["Pilot"].gun_unknown == set()
    assert airborne(watch, [ARMED_SHELLS], t=3.0) == []
    findings = airborne(watch, [dict(SHELLS, count=800)], t=20.0)
    assert len(findings) == 1


# ------------------------------------------------- shot-ledger weapon-name matching

def test_punctuation_variant_weapon_names_match():
    ledger = ShotLedger({"hit_without_shot": {"restart_grace_s": 0}})
    ledger.record_shot(10.0, "Pilot", "AIM_9X")
    assert ledger.check_hit(20.0, "Pilot", "AIM-9X", 1000.0) == []


def test_different_weapon_names_do_not_match():
    ledger = ShotLedger({"hit_without_shot": {"restart_grace_s": 0}})
    ledger.record_shot(10.0, "Pilot", "AIM-120")
    findings = ledger.check_hit(20.0, "Pilot", "AIM-9X", 1000.0)
    assert [f.detector for f in findings] == ["hit_without_shot"]


def test_empty_hit_weapon_still_suppresses_the_finding():
    ledger = ShotLedger({"hit_without_shot": {"restart_grace_s": 0}})
    ledger.record_shot(10.0, "Pilot", "AIM-9X")
    assert ledger.check_hit(20.0, "Pilot", "", 1000.0) == []
    ledger.record_shot(10.0, "Pilot", "")
    assert ledger.check_hit(20.0, "Pilot", "AIM-9X", 1000.0) == []


# ------------------------------------------------- shot-ledger weapon-id matching

def _ledger() -> ShotLedger:
    return ShotLedger({"hit_without_shot": {"restart_grace_s": 0}})


def test_hit_matches_a_shot_by_weapon_id_even_when_names_differ():
    ledger = _ledger()
    ledger.record_shot(10.0, "Pilot", "AIM_120C", 101)
    assert ledger.check_hit(20.0, "Pilot", "SomethingElse", 1000.0, weapon_id=101) == []


def test_hit_with_matching_weapon_id_and_empty_name_is_silent():
    ledger = _ledger()
    ledger.record_shot(10.0, "Pilot", "AIM-120C", 101)
    assert ledger.check_hit(20.0, "Pilot", "", 1000.0, weapon_id=101) == []


def test_differing_weapon_ids_fall_back_to_the_name_match():
    ledger = _ledger()
    ledger.record_shot(10.0, "Pilot", "AIM-120C", 101)
    assert ledger.check_hit(20.0, "Pilot", "AIM-120C", 1000.0, weapon_id=202) == []


def test_differing_weapon_ids_and_names_raise_a_finding_with_the_ids():
    ledger = _ledger()
    ledger.record_shot(10.0, "Pilot", "AIM-120C", 101)
    findings = ledger.check_hit(20.0, "Pilot", "AIM-9X", 1000.0, weapon_id=202)
    assert [f.detector for f in findings] == ["hit_without_shot"]
    assert findings[0].measured["weapon_id"] == 202
    assert findings[0].measured["shot_weapon_ids"] == [101]
    assert findings[0].measured["shots_in_window"] == ["AIM-120C"]


def test_hit_without_id_needs_a_name_match():
    ledger = _ledger()
    ledger.record_shot(10.0, "Pilot", "AIM-120C", 101)
    findings = ledger.check_hit(20.0, "Pilot", "AIM-9X", 1000.0)
    assert [f.detector for f in findings] == ["hit_without_shot"]
    assert findings[0].measured["weapon_id"] is None


def test_hit_without_id_and_matching_name_is_silent():
    ledger = _ledger()
    ledger.record_shot(10.0, "Pilot", "AIM-120C", 101)
    assert ledger.check_hit(20.0, "Pilot", "AIM-120C", 1000.0) == []


# ------------------------------------------------- shot-ledger correlation window

def test_default_window_correlates_a_hit_150_s_after_the_shot():
    ledger = _ledger()
    ledger.record_shot(0.0, "Pilot", "AIM-120C", 101)
    assert ledger.check_hit(150.0, "Pilot", "AIM-120C", 20000.0, weapon_id=101) == []


def test_default_window_reports_a_hit_200_s_after_the_shot():
    ledger = _ledger()
    ledger.record_shot(0.0, "Pilot", "AIM-120C", 101)
    findings = ledger.check_hit(200.0, "Pilot", "AIM-120C", 20000.0, weapon_id=101)
    assert [f.detector for f in findings] == ["hit_without_shot"]


# ------------------------------------------------- shot-ledger hit evidence

def test_hit_after_an_old_shot_carries_the_last_shot_and_hit_event():
    ledger = _ledger()
    shot = {"eventName": "S_EVENT_SHOT", "time": 10.0,
            "initiator": {"name": "Pilot"}, "weapon": {"name": "AIM-120C", "id": 101}}
    hit = {"eventName": "S_EVENT_HIT", "time": 400.0,
           "initiator": {"name": "Pilot"}, "target": {"type": "UNIT", "name": "Target"},
           "weapon": {"name": "AIM-9X", "id": 202}, "distance": 2500.0}
    ledger.record_shot(10.0, "Pilot", "AIM-120C", 101, event=shot)
    findings = ledger.check_hit(400.0, "Pilot", "AIM-9X", 2500.0, target="Target",
                                weapon_id=202, hit_event=hit)
    assert [f.detector for f in findings] == ["hit_without_shot"]
    measured = findings[0].measured
    assert measured["shots_in_window"] == []
    assert measured["shot_weapon_ids"] == []
    assert measured["last_shot"] == {"age_s": 390.0, "payload": shot}
    assert measured["hit_event"] == hit
    assert measured["hit_event"]["weapon"]["name"] == "AIM-9X"
    assert measured["hit_event"]["distance"] == 2500.0
    assert measured["hit_event"]["target"]["name"] == "Target"


def test_hit_with_no_previous_shot_has_a_null_last_shot():
    ledger = _ledger()
    hit = {"eventName": "S_EVENT_HIT", "time": 20.0,
           "initiator": {"name": "Pilot"}, "weapon": {"name": "AIM-9X"},
           "distance": 900.0, "target": {"type": "UNIT", "name": "Target"}}
    findings = ledger.check_hit(20.0, "Pilot", "AIM-9X", 900.0, target="Target",
                                hit_event=hit)
    assert [f.detector for f in findings] == ["hit_without_shot"]
    assert findings[0].measured["last_shot"] is None
    assert findings[0].measured["hit_event"] == hit


def test_hit_evidence_is_json_serialisable_and_sanitised():
    import json

    class Opaque:
        def __str__(self):
            return "opaque"

    ledger = _ledger()
    shot = {"eventName": "S_EVENT_SHOT", "flags": {"a", "b"},
            "pos": (1.0, 2.0, 3.0), "opaque": Opaque()}
    hit = {"eventName": "S_EVENT_HIT", "flags": {"x"}, "distance": float("nan")}
    ledger.record_shot(10.0, "Pilot", "AIM-120C", event=shot)
    findings = ledger.check_hit(20.0, "Pilot", "AIM-9X", 100.0, hit_event=hit)
    measured = findings[0].measured
    payload = json.dumps(measured, allow_nan=False)
    assert '"last_shot"' in payload
    assert measured["last_shot"]["payload"]["flags"] == ["a", "b"]
    assert measured["last_shot"]["payload"]["pos"] == [1.0, 2.0, 3.0]
    assert measured["last_shot"]["payload"]["opaque"] == "opaque"
    assert measured["hit_event"]["flags"] == ["x"]
    assert measured["hit_event"]["distance"] is None


def test_last_shot_is_cleared_on_reset():
    ledger = _ledger()
    ledger.record_shot(10.0, "Pilot", "AIM-120C")
    ledger.reset()
    findings = ledger.check_hit(20.0, "Pilot", "AIM-9X", 1000.0)
    assert findings[0].measured["last_shot"] is None


# ------------------------------------------------- duplicate typeName entries aggregate

AGM114 = {"typeName": "weapons.missiles.AGM_114", "category": 4, "count": 8}


def test_duplicate_type_name_entries_sum_into_the_baseline():
    watch = WeaponWatch({})
    ground(watch, [AGM114, dict(AGM114)])
    state = watch.players["Pilot"]
    assert state.baseline == {"weapons.missiles.AGM_114": 16}
    assert state.baseline_gun == 0


def test_nine_shots_from_a_2x8_hellfire_loadout_are_silent():
    watch = WeaponWatch({})
    ground(watch, [AGM114, dict(AGM114)])
    fired = []
    for index in range(9):
        fired.extend(watch.record_shot(1.0 + index, "Pilot", "weapons.missiles.AGM_114"))
    assert fired == []


def test_seventeen_shots_from_a_2x8_hellfire_loadout_raise_a_finding():
    watch = WeaponWatch({})
    ground(watch, [AGM114, dict(AGM114)])
    fired = []
    for index in range(17):
        fired.extend(watch.record_shot(1.0 + index, "Pilot", "weapons.missiles.AGM_114"))
    assert len(fired) == 1
    assert fired[0].measured == {
        "weapon": "weapons.missiles.AGM_114", "shots": 17, "carried": 16,
        "carried_by_weapon": {"weapons.missiles.AGM_114": 16},
        "baseline_entries": [{"weapon": "weapons.missiles.AGM_114", "count": 16}],
    }
    assert fired[0].detail == "fired 17 rounds of weapons.missiles.AGM_114; loadout held 16"


def test_duplicate_shell_entries_sum_into_gun_shells():
    watch = WeaponWatch({})
    half = dict(SHELLS, count=300)
    ground(watch, [half, dict(half)])
    state = watch.players["Pilot"]
    assert state.baseline == {"weapons.shells.M61_20_HE": 600}
    assert state.baseline_gun == 600
    for index in range(600):
        assert watch.record_shot(1.0 + index, "Pilot", "Gun") == []
    findings = watch.record_shot(700.0, "Pilot", "Gun")
    assert len(findings) == 1
    assert findings[0].measured == {
        "weapon": "Gun", "shots": 601, "carried": 600,
        "carried_by_weapon": {"Gun": 600},
        "baseline_entries": [{"weapon": "weapons.shells.M61_20_HE", "count": 600}],
    }


def test_first_non_negative_category_is_kept_when_duplicate_entries_disagree():
    watch = WeaponWatch({})
    unknown = {"typeName": "weapons.shells.M61_20_HE", "category": -1, "count": 300}
    ground(watch, [unknown, dict(SHELLS, count=300), dict(SHELLS, category=4, count=100)])
    state = watch.players["Pilot"]
    assert state.baseline == {"weapons.shells.M61_20_HE": 700}
    assert state.baseline_gun == 700


# ------------------------------------------------- air-start warmup adopts a growing loadout

HELLFIRE = {"typeName": "weapons.missiles.AGM_114", "category": 4}
EIGHT_HELLFIRES = [dict(HELLFIRE, count=8)]
SIXTEEN_HELLFIRES = [dict(HELLFIRE, count=8), dict(HELLFIRE, count=8)]


def test_apache_air_start_loadout_8_to_16_during_warmup_then_9th_shot_is_silent():
    watch = WeaponWatch({})
    assert airborne(watch, EIGHT_HELLFIRES, t=1.0, aircraft_type="AH-64D_BLK_II") == []
    assert airborne(watch, SIXTEEN_HELLFIRES, t=3.0,
                    aircraft_type="AH-64D_BLK_II") == []
    state = watch.players["Pilot"]
    assert state.baseline == {"weapons.missiles.AGM_114": 16}
    fired = []
    for index in range(9):
        fired.extend(watch.record_shot(
            4.0 + index, "Pilot", "weapons.missiles.AGM_114"))
    assert fired == []
    # the first sample after the warmup keeps the adopted 16-round baseline
    assert airborne(watch, [dict(HELLFIRE, count=7)], t=20.0,
                    aircraft_type="AH-64D_BLK_II") == []
    for index in range(10):
        fired.extend(watch.record_shot(
            21.0 + index, "Pilot", "weapons.missiles.AGM_114"))
    assert len(fired) == 1
    assert fired[0].measured["carried"] == 16
    assert fired[0].measured["shots"] == 17


def test_air_start_rise_during_warmup_is_adopted_not_flagged():
    watch = WeaponWatch({})
    assert airborne(watch, [AIM9X], t=1.0) == []
    assert airborne(watch, [dict(AIM9X, count=3)], t=5.0) == []
    assert watch.players["Pilot"].baseline == {"weapons.missiles.AIM_9X": 3}


def test_air_start_drop_during_warmup_does_not_lower_the_baseline():
    watch = WeaponWatch({})
    assert airborne(watch, [dict(AIM9X, count=4)], t=1.0) == []
    assert airborne(watch, [dict(AIM9X, count=2)], t=4.0) == []  # a shot while warming up
    assert watch.players["Pilot"].baseline == {"weapons.missiles.AIM_9X": 4}
    # a later snapshot below the baseline is not a rise either
    assert airborne(watch, [dict(AIM9X, count=2)], t=12.0) == []


def test_post_warmup_rise_above_the_adopted_baseline_flags():
    watch = WeaponWatch({})
    assert airborne(watch, EIGHT_HELLFIRES, t=1.0) == []
    assert airborne(watch, SIXTEEN_HELLFIRES, t=3.0) == []
    findings = airborne(watch, [dict(HELLFIRE, count=17)], t=15.0)
    assert len(findings) == 1
    assert findings[0].detail == (
        "ammo count of weapons.missiles.AGM_114 rose from 16 to 17 in the air")
    assert findings[0].measured["baseline_entries"] == [
        {"weapon": "weapons.missiles.AGM_114", "count": 16}]


def test_post_warmup_9th_shot_over_an_8_round_loadout_flags():
    watch = WeaponWatch({})
    assert airborne(watch, EIGHT_HELLFIRES, t=1.0) == []
    fired = []
    for index in range(9):
        fired.extend(watch.record_shot(12.0 + index, "Pilot", "weapons.missiles.AGM_114"))
    assert len(fired) == 1
    assert fired[0].detail == "fired 9 rounds of weapons.missiles.AGM_114; loadout held 8"
    assert fired[0].measured == {
        "weapon": "weapons.missiles.AGM_114", "shots": 9, "carried": 8,
        "carried_by_weapon": {"weapons.missiles.AGM_114": 8},
        "baseline_entries": [{"weapon": "weapons.missiles.AGM_114", "count": 8}],
    }


def test_shots_above_the_adopted_baseline_during_warmup_flag_when_warmup_ends():
    watch = WeaponWatch({})
    assert airborne(watch, EIGHT_HELLFIRES, t=1.0) == []
    for index in range(9):
        assert watch.record_shot(2.0 + index, "Pilot", "weapons.missiles.AGM_114") == []
    findings = airborne(watch, [dict(HELLFIRE, count=0)], t=12.0)
    assert len(findings) == 1
    assert findings[0].detail == "fired 9 rounds of weapons.missiles.AGM_114; loadout held 8"
    assert findings[0].measured["baseline_entries"] == [
        {"weapon": "weapons.missiles.AGM_114", "count": 8}]


# ------------------------------------------------- weapon family (base name borrows variants)

AGM114K = {"typeName": "weapons.missiles.AGM_114K", "category": 4, "count": 8}
AIM9 = {"typeName": "weapons.missiles.AIM_9", "category": 4, "count": 2}


def test_apache_mixed_hellfire_11_shots_under_base_name_are_silent():
    watch = WeaponWatch({})
    ground(watch, [AGM114, AGM114K])
    fired = []
    for index in range(11):
        fired.extend(watch.record_shot(1.0 + index, "Pilot", "weapons.missiles.AGM_114"))
    assert fired == []


def test_apache_mixed_hellfire_17_shots_report_the_family_total():
    watch = WeaponWatch({})
    ground(watch, [AGM114, AGM114K])
    fired = []
    for index in range(17):
        fired.extend(watch.record_shot(1.0 + index, "Pilot", "weapons.missiles.AGM_114"))
    assert len(fired) == 1
    finding = fired[0]
    assert finding.detail == "fired 17 rounds of weapons.missiles.AGM_114; loadout held 16"
    assert finding.measured["carried"] == 16
    assert finding.measured["carried_by_weapon"] == {
        "weapons.missiles.AGM_114": 8, "weapons.missiles.AGM_114K": 8}


def test_more_specific_shot_does_not_borrow_a_shorter_entry():
    watch = WeaponWatch({})
    ground(watch, [AIM9])
    findings = watch.record_shot(1.0, "Pilot", "weapons.missiles.AIM_9X")
    assert len(findings) == 1
    assert findings[0].detail == "fired 1 rounds of weapons.missiles.AIM_9X; loadout held 0"
    assert findings[0].measured["carried"] == 0
    assert findings[0].measured["carried_by_weapon"] == {}


def test_non_prefix_weapon_names_keep_exact_counting():
    watch = WeaponWatch({})
    ground(watch, [AIM120])
    assert watch.record_shot(1.0, "Pilot", "weapons.missiles.AIM_120C") == []
    assert watch.record_shot(2.0, "Pilot", "weapons.missiles.AIM_120C") == []
    assert watch.record_shot(3.0, "Pilot", "weapons.missiles.AIM_120C") == []
    assert watch.record_shot(4.0, "Pilot", "weapons.missiles.AIM_120C") == []
    findings = watch.record_shot(5.0, "Pilot", "weapons.missiles.AIM_120C")
    assert len(findings) == 1
    assert findings[0].measured["carried"] == 4
    assert findings[0].measured["carried_by_weapon"] == {
        "weapons.missiles.AIM_120C": 4}


def test_rise_in_a_variant_is_measured_on_the_family_total():
    watch = WeaponWatch({})
    ground(watch, [AGM114, AGM114K])
    airborne(watch, [AGM114, AGM114K], t=2.0)
    findings = airborne(watch, [AGM114, dict(AGM114K, count=9)], t=20.0)
    assert len(findings) == 1
    assert findings[0].detail == (
        "ammo count of weapons.missiles.AGM_114 rose from 16 to 17 in the air")
    assert findings[0].measured["count"] == 17
    assert findings[0].measured["baseline"] == 16
    assert findings[0].measured["carried_by_weapon"] == {
        "weapons.missiles.AGM_114": 8, "weapons.missiles.AGM_114K": 8}


def test_variant_rise_that_keeps_the_family_total_is_silent():
    watch = WeaponWatch({})
    ground(watch, [AGM114, AGM114K])
    airborne(watch, [AGM114, AGM114K], t=2.0)
    # the base drops while the variant rises: the family total is unchanged
    shifted = [dict(AGM114, count=6), dict(AGM114K, count=9)]
    assert airborne(watch, shifted, t=20.0) == []
