"""Weapon owner byte must match the initiator's owner byte on SHOT, HIT and KILL.

The forwarded ``S_EVENT_SHOT``/``S_EVENT_HIT``/``S_EVENT_KILL`` payload carries
``weapon.id`` = the weapon object's internal DCS id (``event.weapon.id_``, forwarded by
missionstats' Lua as a number). Its low byte is the owner index: 1 for AI, the player's
mission id for a player-owned weapon. The initiator's internal object id carries the owner
byte the weapon must match. The counter is framework-free; the listener turns a mismatch into
one ``ac_incidents`` row and one alert, never a flag and never a sanction.
"""
from __future__ import annotations

import logging

import pytest

from plugins.anticheat.detectors import WeaponOwnerWatch, owner_byte
from plugins.anticheat.listener import AnticheatEventListener

SERVER = "Open Conflict Server 1"

# internal object ids: the low byte is the owner index
REAL_INITIATOR = 16844038        # owner byte 6: Growling Sidewinder S_EVENT_SHOT fixture
REAL_WEAPON = 16910342           # owner byte 6: matches the initiator
PLAYER_UNIT = 0x102E002          # owner byte 2: a player's aircraft
OTHER_UNIT = 0x102E005           # owner byte 5: a second player's aircraft
AI_UNIT = 0x1050001              # owner byte 1: AI / mission owned
AI_WEAPON = 0x1060001            # owner byte 1: AI / mission owned
PLAYER_WEAPON = 0x1050002        # owner byte 2: owned by the player with id 2
OTHER_WEAPON = 0x1050005         # owner byte 5: owned by another owner
UNKNOWN_WEAPON = 0x1050007       # owner byte 7: no matching initiator in the tests
MISMATCH_WEAPON = 0x1050005      # owner byte 5, fired by REAL_INITIATOR (owner 6)

SHOT = {
    "time": 513.524, "channel": "-1", "id": 41, "eventName": "S_EVENT_SHOT",
    "command": "onMissionEvent",
    "initiator": {"name": "Pilot", "type": "UNIT", "unit_name": "Pilot-1",
                  "unit": {"id_": REAL_INITIATOR}},
    "weapon": {"name": "weapons.missiles.AIM_120C", "id": REAL_WEAPON},
}


def shot(weapon_id=REAL_WEAPON, initiator_id=REAL_INITIATOR, name="Pilot",
         t=513.524, event_name="S_EVENT_SHOT") -> dict:
    data = {**SHOT, "time": t, "eventName": event_name,
            "initiator": {"name": name, "type": "UNIT", "unit": {"id_": initiator_id}},
            "weapon": {"name": "weapons.missiles.AIM_120C", "id": weapon_id}}
    return data


def kill(weapon_id=REAL_WEAPON, initiator_id=REAL_INITIATOR, name="Pilot",
         t=513.524) -> dict:
    return {**shot(weapon_id, initiator_id, name, t, "S_EVENT_KILL"),
            "target": {"type": "UNIT", "name": "Target"}}


# ---------------------------------------------------------------- the owner rule

def test_owner_byte_reads_the_low_byte_of_a_positive_integer():
    assert owner_byte(REAL_INITIATOR) == 6
    assert owner_byte(REAL_WEAPON) == 6
    assert owner_byte(PLAYER_UNIT) == 2
    assert owner_byte(0x1050001) == 1


@pytest.mark.parametrize("value", [None, 0, -5, True, False, "1050007", 3.5, {}, []])
def test_owner_byte_rejects_malformed_ids(value):
    assert owner_byte(value) is None


def test_the_real_matching_pair_is_legitimate():
    assert REAL_INITIATOR & 0xFF == 6
    assert REAL_WEAPON & 0xFF == 6
    watch = WeaponOwnerWatch({})
    assert watch.check(1.0, REAL_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C") is None
    assert not watch.pending


def test_a_weapon_owner_byte_different_from_the_initiator_flags():
    watch = WeaponOwnerWatch({})
    finding = watch.check(12.5, MISMATCH_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C")
    assert finding is not None
    assert finding.detector == "injected_spawn"
    assert finding.severity == "critical"
    assert finding.detail == (
        f"weapon AIM-120C object id {MISMATCH_WEAPON} has owner 5 but the initiator has "
        f"owner 6")
    assert finding.measured == {
        "weapon": "AIM-120C", "weapon_id": MISMATCH_WEAPON,
        "weapon_owner_byte": 5, "initiator_object_id": REAL_INITIATOR,
        "initiator_owner_byte": 6, "shooter": "Pilot",
    }
    assert "known_player_ids" not in finding.measured
    assert finding.expected == {"weapon_owner_byte": 6}
    assert watch.pending, "a raised finding waits for its alert before it is committed"
    watch.confirm()
    assert not watch.pending


def test_ai_weapon_from_ai_initiator_passes():
    watch = WeaponOwnerWatch({})
    assert watch.check(1.0, AI_WEAPON, "Pilot", AI_UNIT, "Gun") is None


def test_ai_weapon_from_a_player_initiator_flags():
    watch = WeaponOwnerWatch({})
    finding = watch.check(1.0, AI_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C")
    assert finding is not None
    assert finding.measured["weapon_owner_byte"] == 1
    assert finding.measured["initiator_owner_byte"] == 6
    assert "has owner 1 but the initiator has owner 6" in finding.detail


def test_player_weapon_from_an_ai_initiator_flags():
    watch = WeaponOwnerWatch({})
    finding = watch.check(1.0, PLAYER_WEAPON, "Pilot", AI_UNIT, "AIM-120C")
    assert finding is not None
    assert finding.measured["weapon_owner_byte"] == 2
    assert finding.measured["initiator_owner_byte"] == 1


@pytest.mark.parametrize("weapon_id", [None, 0, -3, True, "1050007", 3.5])
def test_malformed_or_missing_weapon_id_never_produces_a_finding(weapon_id):
    watch = WeaponOwnerWatch({})
    assert watch.check(1.0, weapon_id, "Pilot", REAL_INITIATOR, "AIM-120C") is None


@pytest.mark.parametrize("initiator_id", [None, 0, -3, True, "16844038", 3.5])
def test_malformed_or_missing_initiator_id_never_produces_a_finding(initiator_id):
    watch = WeaponOwnerWatch({})
    assert watch.check(1.0, PLAYER_WEAPON, "Pilot", initiator_id, "AIM-120C") is None


def test_the_same_weapon_id_is_checked_once_so_hit_and_kill_do_not_repeat_it():
    watch = WeaponOwnerWatch({})
    first = watch.check(1.0, MISMATCH_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C")
    assert first is not None
    watch.confirm()
    assert watch.check(2.0, MISMATCH_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C") is None
    assert watch.check(3.0, MISMATCH_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C") is None


def test_a_second_mismatch_inside_the_cooldown_is_suppressed_and_one_after_it_is_not():
    watch = WeaponOwnerWatch({"injected_spawn": {"cooldown_s": 120.0}})
    first = watch.check(500.0, MISMATCH_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C")
    assert first is not None
    watch.confirm()
    inside = watch.check(560.0, MISMATCH_WEAPON + 0x100, "Pilot", REAL_INITIATOR, "AIM-120C")
    assert inside is None
    after = watch.check(700.0, MISMATCH_WEAPON + 0x200, "Pilot", REAL_INITIATOR, "AIM-120C")
    assert after is not None


def test_the_mission_clock_going_backwards_restarts_the_cooldown():
    watch = WeaponOwnerWatch({"injected_spawn": {"cooldown_s": 120.0}})
    assert watch.check(500.0, MISMATCH_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C") is not None
    watch.confirm()
    assert watch.check(10.0, MISMATCH_WEAPON + 0x100, "Pilot", REAL_INITIATOR,
                       "AIM-120C") is not None


def test_a_withdrawn_finding_does_not_start_the_cooldown():
    watch = WeaponOwnerWatch({"injected_spawn": {"cooldown_s": 120.0}})
    assert watch.check(500.0, MISMATCH_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C") is not None
    watch.rearm()
    assert not watch.pending
    assert watch.check(501.0, MISMATCH_WEAPON + 0x100, "Pilot", REAL_INITIATOR,
                       "AIM-120C") is not None


def test_disabled_detector_is_silent():
    watch = WeaponOwnerWatch({"injected_spawn": {"enabled": False}})
    assert watch.check(1.0, MISMATCH_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C") is None


def test_reset_clears_seen_ids_and_cooldown():
    watch = WeaponOwnerWatch({"injected_spawn": {"cooldown_s": 120.0}})
    assert watch.check(500.0, MISMATCH_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C") is not None
    watch.confirm()
    watch.reset()
    assert watch.check(501.0, MISMATCH_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C") is not None


# ---------------------------------------------------------------- the listener

class Store:
    """Stands in for ``apool``: records every statement the handler executes."""

    def __init__(self):
        self.calls = []

    def connection(self):
        store = self

        class Cursor:
            async def execute(self, sql, params=None):
                store.calls.append((" ".join(sql.split()), params))

            async def fetchone(self):
                return (1,)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class Conn:
            def cursor(self):
                return Cursor()

            async def execute(self, sql, params=None):
                store.calls.append((" ".join(sql.split()), params))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return Conn()


class Alerts:
    def __init__(self):
        self.sent = []

    async def alert(self, **kwargs):
        self.sent.append(kwargs)


class Spectator:
    name = "Peeky"
    ucid = "spectator-ucid"
    ipaddr = "203.0.113.7"
    slot = -1


class Pilot:
    name = "Pilot"
    ucid = "pilot-ucid"
    ipaddr = "203.0.113.8"
    slot = 3


class FakeServer:
    name = SERVER

    def get_active_players(self):
        return [Spectator(), Pilot()]

    def get_player(self, name=None):
        return Pilot() if name == "Pilot" else None

    async def send_to_dcs(self, message: dict) -> None:
        return None


def build(store=None):
    listener = object.__new__(AnticheatEventListener)
    listener.plugin = type("P", (), {
        "get_config": staticmethod(lambda server, **kwargs: {"enabled": True})})()
    listener.states = {}
    listener.apool = store or Store()
    listener.log = logging.getLogger("test.anticheat.weapon_owner")
    return listener


async def dispatch(listener, data):
    await AnticheatEventListener.onMissionEvent.callback(listener, FakeServer(), data)


@pytest.fixture
def bot_alert(monkeypatch):
    import plugins.anticheat.listener as listener_module

    alerts = Alerts()

    class Bot:
        alert = staticmethod(alerts.alert)

    monkeypatch.setattr(listener_module.ServiceRegistry, "get", staticmethod(lambda _service: Bot))
    return alerts


def _incidents(store):
    return [call for call in store.calls if call[0].startswith("INSERT INTO ac_incidents")]


@pytest.mark.asyncio
@pytest.mark.parametrize("weapon_id,initiator_id", [
    (REAL_WEAPON, REAL_INITIATOR),
    (PLAYER_WEAPON, PLAYER_UNIT),
    (AI_WEAPON, AI_UNIT),
])
async def test_matching_owner_bytes_produce_no_incident_and_no_alert(
        bot_alert, weapon_id, initiator_id):
    listener = build()
    await dispatch(listener, shot(weapon_id, initiator_id))
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
async def test_malformed_or_missing_weapon_id_produces_nothing(bot_alert):
    listener = build()
    payload = shot()
    for weapon in ({"name": "AIM-120C"}, {"name": "AIM-120C", "id": None},
                   {"name": "AIM-120C", "id": "1050007"}, {"name": "AIM-120C", "id": True},
                   {"name": "AIM-120C", "id": 0}, []):
        await dispatch(listener, {**payload, "weapon": weapon})
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
async def test_missing_initiator_object_id_produces_nothing(bot_alert):
    listener = build()
    payload = shot(MISMATCH_WEAPON)
    payload["initiator"] = {"name": "Pilot", "type": "UNIT"}
    await dispatch(listener, payload)
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
async def test_owner_mismatch_records_one_incident_and_one_alert(bot_alert):
    listener = build()
    await dispatch(listener, shot(MISMATCH_WEAPON))

    inserts = _incidents(listener.apool)
    assert len(inserts) == 1, listener.apool.calls
    sql, params = inserts[0]
    server_name, detector, severity, mission_time, payload, detail = params
    assert (server_name, detector, severity) == (SERVER, "injected_spawn", "critical")
    assert mission_time == pytest.approx(513.524)
    assert "has owner 5 but the initiator has owner 6" in detail
    assert payload.obj["weapon_id"] == MISMATCH_WEAPON
    assert payload.obj["weapon_owner_byte"] == 5
    assert payload.obj["initiator_object_id"] == REAL_INITIATOR
    assert payload.obj["initiator_owner_byte"] == 6
    assert payload.obj["shooter"] == "Pilot"
    assert payload.obj["shooter_ucid"] == "pilot-ucid"
    assert "known_player_ids" not in payload.obj
    assert payload.obj["event"]["weapon"]["id"] == MISMATCH_WEAPON

    assert len(bot_alert.sent) == 1, bot_alert.sent
    alert = bot_alert.sent[0]
    assert alert["title"] == "Anti-cheat: weapon owner mismatch"
    message = alert["message"]
    assert "owner byte 5" in message
    assert "owner byte 6" in message
    assert str(MISMATCH_WEAPON) in message
    assert "known player" not in message.lower()
    assert "candidate only, not proof" in message
    assert "nothing was sanctioned" in message
    assert "no player is accused" in message

    # nothing is attributed to a player: no session, no evidence row, no flag
    assert [call for call in listener.apool.calls if "ac_flags" in call[0]] == []
    assert [call for call in listener.apool.calls if "ac_sessions" in call[0]] == []
    assert [call for call in listener.apool.calls if "ac_evidence" in call[0]] == []


@pytest.mark.asyncio
async def test_ai_weapon_from_a_player_initiator_flags_through_the_listener(bot_alert):
    listener = build()
    await dispatch(listener, shot(AI_WEAPON, REAL_INITIATOR))
    inserts = _incidents(listener.apool)
    assert len(inserts) == 1
    assert inserts[0][1][4].obj["weapon_owner_byte"] == 1
    assert inserts[0][1][4].obj["initiator_owner_byte"] == 6
    assert len(bot_alert.sent) == 1


@pytest.mark.asyncio
async def test_a_hit_with_the_same_weapon_id_does_not_repeat_the_incident(bot_alert):
    listener = build()
    await dispatch(listener, shot(MISMATCH_WEAPON))
    hit = {**shot(MISMATCH_WEAPON),
           "eventName": "S_EVENT_HIT",
           "target": {"type": "UNIT", "name": "Target"},
           "distance": 1000.0}
    await dispatch(listener, hit)
    assert len(_incidents(listener.apool)) == 1
    assert len(bot_alert.sent) == 1


@pytest.mark.asyncio
async def test_kill_event_is_checked_and_records_one_incident(bot_alert):
    listener = build()
    await dispatch(listener, kill(MISMATCH_WEAPON))

    inserts = _incidents(listener.apool)
    assert len(inserts) == 1, listener.apool.calls
    server_name, detector, severity, mission_time, payload, detail = inserts[0][1]
    assert (server_name, detector, severity) == (SERVER, "injected_spawn", "critical")
    assert mission_time == pytest.approx(513.524)
    assert "has owner 5 but the initiator has owner 6" in detail
    assert payload.obj["weapon_owner_byte"] == 5
    assert payload.obj["initiator_owner_byte"] == 6
    assert payload.obj["event"]["eventName"] == "S_EVENT_KILL"
    assert len(bot_alert.sent) == 1


@pytest.mark.asyncio
async def test_kill_with_the_same_weapon_id_after_shot_does_not_repeat(bot_alert):
    listener = build()
    await dispatch(listener, shot(MISMATCH_WEAPON))
    await dispatch(listener, kill(MISMATCH_WEAPON, t=515.0))
    assert len(_incidents(listener.apool)) == 1
    assert len(bot_alert.sent) == 1


@pytest.mark.asyncio
async def test_matching_kill_payload_produces_nothing(bot_alert):
    listener = build()
    await dispatch(listener, kill(REAL_WEAPON, REAL_INITIATOR))
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
async def test_kill_without_a_numeric_weapon_id_produces_nothing(bot_alert):
    listener = build()
    payload = kill(MISMATCH_WEAPON)
    payload["weapon"] = {"name": "weapons.missiles.AIM_120C"}
    await dispatch(listener, payload)
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
async def test_a_second_weapon_mismatch_inside_the_cooldown_does_not_alert_again(bot_alert):
    listener = build()
    await dispatch(listener, shot(MISMATCH_WEAPON, t=513.5))
    await dispatch(listener, shot(MISMATCH_WEAPON + 0x100, t=560.0))
    assert len(_incidents(listener.apool)) == 1
    assert len(bot_alert.sent) == 1


@pytest.mark.asyncio
async def test_mission_load_end_clears_weapon_owner_state(bot_alert):
    listener = build()
    await dispatch(listener, shot(MISMATCH_WEAPON))
    state = listener._state(FakeServer())
    assert state.weapon_owner._seen_ids
    await AnticheatEventListener.onMissionLoadEnd.callback(listener, FakeServer(), {})
    assert state.weapon_owner._seen_ids == set()
    assert state.weapon_owner._last_finding is None
    assert state.weapon_alert is None
    # the same weapon id is checked afresh after a new mission starts
    await dispatch(listener, shot(MISMATCH_WEAPON, t=10.0))
    assert len(_incidents(listener.apool)) == 2
