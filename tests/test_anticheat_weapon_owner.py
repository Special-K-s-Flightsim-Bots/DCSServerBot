"""Weapon owner byte must match the player in the firing unit on SHOT, HIT and KILL.

The forwarded ``S_EVENT_SHOT``/``S_EVENT_HIT``/``S_EVENT_KILL`` payload carries
``weapon.id`` = the weapon object's internal DCS id (``event.weapon.id_``, forwarded by
missionstats' Lua as a number). Its low byte is the owner index: 1 for AI, the player's
mission net id for a player-owned weapon. The expected owner is the active player sitting in
the firing unit (resolved by the initiator's player name or the unit's object id); without a
seated player it is the initiator's own owner byte. A Combined Arms player in an AI-owned
vehicle owns the weapons it fires. A mismatch attributed to a resolved player is a player
finding; only an unresolvable mismatch is one ``ac_incidents`` row and one alert.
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
OTHER_WEAPON = 0x1050005         # owner byte 5: owned by player id 5
UNKNOWN_WEAPON = 0x1050007       # owner byte 7: no active player carries id 7
MISMATCH_WEAPON = 0x1050005      # owner byte 5, fired by REAL_INITIATOR (owner 6)
# S_EVENT_SHOT of a Combined Arms player in a server-spawned T-72B: unit owner 1, weapon owner 2
TANK_UNIT = 16884737
TANK_WEAPON = 33568002
TANK_SHELLS = "weapons.shells.2A46M_125_AP"
PLAYER_NAME = "[JDS] Special K"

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


def test_player_in_an_ai_unit_owns_the_weapons_the_unit_fires():
    watch = WeaponOwnerWatch({})
    finding = watch.check(1.0, PLAYER_WEAPON, PLAYER_NAME, AI_UNIT, TANK_SHELLS,
                          unit_player_id=2, unit_player_name=PLAYER_NAME)
    assert finding is None
    assert not watch.pending


def test_player_in_an_ai_unit_fires_a_foreign_weapon_flags():
    watch = WeaponOwnerWatch({})
    finding = watch.check(1.0, UNKNOWN_WEAPON, PLAYER_NAME, AI_UNIT, TANK_SHELLS,
                          unit_player_id=2, unit_player_name=PLAYER_NAME)
    assert finding is not None
    assert finding.detail == (
        f"weapon {TANK_SHELLS} object id {UNKNOWN_WEAPON} has owner 7 but the player in the "
        f"unit has owner 2")
    assert finding.measured["weapon_owner_byte"] == 7
    assert finding.measured["unit_player"] == PLAYER_NAME
    assert finding.measured["unit_player_id"] == 2
    assert finding.expected == {"weapon_owner_byte": 2}


def test_player_in_a_player_owned_unit_keeps_the_owner_byte_rule():
    watch = WeaponOwnerWatch({})
    finding = watch.check(1.0, AI_WEAPON, "Pilot", REAL_INITIATOR, "AIM-120C",
                          unit_player_id=6, unit_player_name="Pilot")
    assert finding is not None
    assert finding.expected == {"weapon_owner_byte": 6}
    assert finding.detail == (
        f"weapon AIM-120C object id {AI_WEAPON} has owner 1 but the player in the unit has "
        f"owner 6")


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
        return True


class Spectator:
    name = "Peeky"
    ucid = "spectator-ucid"
    ipaddr = "203.0.113.7"
    slot = -1
    id = 3
    active = True
    unit_id = 0


class Pilot:
    name = "Pilot"
    ucid = "pilot-ucid"
    ipaddr = "203.0.113.8"
    slot = 3
    id = 6
    active = True
    unit_id = REAL_INITIATOR


class Tanker:
    """A player sitting in a server-spawned (AI-owned) T-72B."""

    name = PLAYER_NAME
    ucid = "specialk-ucid"
    ipaddr = "203.0.113.9"
    slot = 5
    id = 2
    active = True
    unit_id = TANK_UNIT


class OtherPlayer:
    name = "Other"
    ucid = "other-ucid"
    ipaddr = "203.0.113.10"
    slot = 4
    id = 5
    active = True
    unit_id = OTHER_UNIT


class FakeServer:
    name = SERVER
    settings = {}

    def __init__(self, players=None):
        self.players = list(players) if players is not None else [Spectator(), Pilot()]

    def get_active_players(self):
        return list(self.players)

    def get_player(self, name=None, active=None):
        for player in self.players:
            if name == player.name:
                return player
        return None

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


async def dispatch(listener, data, server=None):
    await AnticheatEventListener.onMissionEvent.callback(
        listener, server or FakeServer(), data)


@pytest.fixture
def bot_alert(monkeypatch):
    import plugins.anticheat.listener as listener_module

    alerts = Alerts()

    class Bot:
        alert = staticmethod(alerts.alert)

    monkeypatch.setattr(listener_module.ServiceRegistry, "get", staticmethod(lambda _service: Bot))
    return alerts


def _calls(store, prefix):
    return [call for call in store.calls if call[0].startswith(prefix)]


def _incidents(store):
    return _calls(store, "INSERT INTO ac_incidents")


def _evidence(store):
    return _calls(store, "INSERT INTO ac_evidence")


def _flag_writes(store):
    return [call for call in store.calls
            if call[0].startswith("INSERT INTO ac_flags") or call[0].startswith("UPDATE ac_flags")]


def combined_arms_shot(weapon_id=TANK_WEAPON, t=962.002) -> dict:
    """The raw S_EVENT_SHOT body a Combined Arms player in a T-72B produces."""
    return {
        "eventName": "S_EVENT_SHOT",
        "id": 1,
        "time": t,
        "initiator": {
            "coalition": 1, "group": "Tank#001", "id_": TANK_UNIT, "kind": "UNIT",
            "player": PLAYER_NAME, "src": "object", "unit_name": "Tank#001-05",
            "unit_type": "T-72B",
        },
        "initiator_data": {
            "coalition": 1, "mission_id": "1000005", "object_category": 1,
            "object_id": TANK_UNIT, "unit_name": "Tank#001-05", "unit_type": "T-72B",
        },
        "weapon": {
            "coalition": 1, "id_": weapon_id, "kind": "WEAPON", "src": "object",
            "unit_type": TANK_SHELLS,
        },
        "weapon_name": "2A46M_125_AP",
    }


def tank_ammo_block(uid=TANK_UNIT) -> dict:
    return {"name": PLAYER_NAME, "uid": uid, "in_air": 0, "unit_category": 2,
            "list": [{"typeName": TANK_SHELLS, "category": 0, "count": 10}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("weapon_id,initiator_id,name", [
    (REAL_WEAPON, REAL_INITIATOR, "Pilot"),
    (PLAYER_WEAPON, PLAYER_UNIT, ""),
    (AI_WEAPON, AI_UNIT, ""),
])
async def test_matching_owner_bytes_produce_no_incident_and_no_alert(
        bot_alert, weapon_id, initiator_id, name):
    listener = build()
    await dispatch(listener, shot(weapon_id, initiator_id, name))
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
async def test_owner_mismatch_is_attributed_to_the_player_and_after_a_finding(bot_alert):
    listener = build()
    await dispatch(listener, shot(MISMATCH_WEAPON))

    assert _incidents(listener.apool) == []
    evidence = _evidence(listener.apool)
    assert len(evidence) == 1, listener.apool.calls
    params = evidence[0][1]
    assert params[0] == 1                       # session id
    assert params[1:4] == ("injected_spawn", "critical", pytest.approx(513.524))
    measured = params[4].obj
    assert measured["weapon_owner_byte"] == 5
    assert measured["initiator_object_id"] == REAL_INITIATOR
    assert measured["initiator_owner_byte"] == 6
    assert measured["unit_player"] == "Pilot"
    assert measured["unit_player_id"] == 6
    assert measured["attributed_player"] == "Pilot"
    assert "has owner 5 but the player in the unit has owner 6" in params[6]

    flags = _flag_writes(listener.apool)
    assert len(flags) == 1, listener.apool.calls
    assert flags[0][1][4] == "pilot-ucid"

    assert len(bot_alert.sent) == 1, bot_alert.sent
    alert = bot_alert.sent[0]
    assert alert["title"] == "Anti-cheat: suspicious activity"
    message = alert["message"]
    assert "Player Pilot (pilot-ucid)" in message
    assert "injected_spawn" in message
    assert "owner 5" in message
    assert "owner 6" in message
    assert "nothing was sanctioned" in message


@pytest.mark.asyncio
async def test_ai_weapon_from_a_player_initiator_is_a_player_finding(bot_alert):
    listener = build()
    await dispatch(listener, shot(AI_WEAPON, REAL_INITIATOR))
    assert _incidents(listener.apool) == []
    evidence = _evidence(listener.apool)
    assert len(evidence) == 1
    measured = evidence[0][1][4].obj
    assert measured["weapon_owner_byte"] == 1
    assert measured["initiator_owner_byte"] == 6
    assert measured["attributed_player"] == "Pilot"
    assert len(bot_alert.sent) == 1


@pytest.mark.asyncio
async def test_combined_arms_t72b_shot_is_not_a_finding_and_belongs_to_the_player(bot_alert):
    listener = build()
    server = FakeServer([Spectator(), Pilot(), Tanker()])
    state = listener._state(server)
    state.sampling_sent = True
    await AnticheatEventListener.acSamples.callback(listener, server, {
        "command": "acSamples", "t": 1.0, "rows": [], "ammo": [tank_ammo_block()]})
    assert PLAYER_NAME not in state.weapons.players, "a ground unit keeps no ammo baseline"

    for index in range(3):
        await dispatch(listener, combined_arms_shot(TANK_WEAPON + index * 0x100), server)

    assert listener.apool.calls == []
    assert bot_alert.sent == []
    assert len(state.ledger.shots[PLAYER_NAME]) == 3
    assert state.weapon_owner._seen_ids == set(), "the legitimate owner check never flags"


@pytest.mark.asyncio
async def test_missionstats_combined_arms_shot_is_not_a_finding(bot_alert):
    listener = build()
    server = FakeServer([Tanker()])
    payload = {
        "eventName": "S_EVENT_SHOT", "time": 962.002,
        "initiator": {"name": PLAYER_NAME, "type": "UNIT", "unit": {"id_": TANK_UNIT},
                      "unit_type": "T-72B", "category": 2},
        "weapon": {"name": TANK_SHELLS, "id": TANK_WEAPON},
    }
    await dispatch(listener, payload, server)
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
async def test_a_truly_foreign_weapon_on_a_seated_player_is_a_finding(bot_alert):
    listener = build()
    server = FakeServer([Spectator(), Tanker()])
    await dispatch(listener, combined_arms_shot(UNKNOWN_WEAPON), server)

    assert _incidents(listener.apool) == []
    evidence = _evidence(listener.apool)
    assert len(evidence) == 1, listener.apool.calls
    measured = evidence[0][1][4].obj
    assert measured["weapon_owner_byte"] == 7
    assert measured["attributed_player"] == PLAYER_NAME
    assert "has owner 7 but the player in the unit has owner 2" in evidence[0][1][6]
    flags = _flag_writes(listener.apool)
    assert len(flags) == 1 and flags[0][1][4] == "specialk-ucid"
    assert len(bot_alert.sent) == 1


@pytest.mark.asyncio
async def test_a_weapon_of_another_active_player_is_attributed_to_that_player(bot_alert):
    listener = build()
    server = FakeServer([Tanker(), OtherPlayer()])
    await dispatch(listener, combined_arms_shot(OTHER_WEAPON), server)

    assert _incidents(listener.apool) == []
    evidence = _evidence(listener.apool)
    assert len(evidence) == 1
    measured = evidence[0][1][4].obj
    assert measured["attributed_player"] == "Other"
    flags = _flag_writes(listener.apool)
    assert len(flags) == 1 and flags[0][1][4] == "other-ucid"
    assert len(bot_alert.sent) == 1
    assert "Player Other (other-ucid)" in bot_alert.sent[0]["message"]


@pytest.mark.asyncio
async def test_an_unresolvable_mismatch_stays_a_server_incident(bot_alert):
    listener = build()
    payload = shot(MISMATCH_WEAPON)
    payload["initiator"] = {"type": "UNIT", "unit": {"id_": AI_UNIT}}
    await dispatch(listener, payload)

    inserts = _incidents(listener.apool)
    assert len(inserts) == 1, listener.apool.calls
    sql, params = inserts[0]
    server_name, detector, severity, mission_time, incident_payload, detail = params
    assert (server_name, detector, severity) == (SERVER, "injected_spawn", "critical")
    assert mission_time == pytest.approx(513.524)
    assert "has owner 5 but the initiator has owner 1" in detail
    assert incident_payload.obj["weapon_owner_byte"] == 5
    assert incident_payload.obj["initiator_owner_byte"] == 1
    assert incident_payload.obj["shooter"] == ""
    assert _evidence(listener.apool) == []
    assert _flag_writes(listener.apool) == []

    assert len(bot_alert.sent) == 1
    alert = bot_alert.sent[0]
    assert alert["title"] == "Anti-cheat: weapon owner mismatch"
    assert "owner byte 5" in alert["message"]
    assert "candidate only, not proof" in alert["message"]
    assert "no player is accused" in alert["message"]


@pytest.mark.asyncio
async def test_a_server_spawned_ai_weapon_from_an_ai_unit_is_no_event(bot_alert):
    listener = build()
    payload = shot(AI_WEAPON)
    payload["initiator"] = {"type": "UNIT", "unit": {"id_": AI_UNIT}}
    await dispatch(listener, payload)
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
async def test_a_hit_with_the_same_weapon_id_does_not_repeat_the_finding(bot_alert):
    listener = build()
    await dispatch(listener, shot(MISMATCH_WEAPON))
    hit = {**shot(MISMATCH_WEAPON),
           "eventName": "S_EVENT_HIT",
           "target": {"type": "UNIT", "name": "Target"},
           "distance": 1000.0}
    await dispatch(listener, hit)
    assert len(_evidence(listener.apool)) == 1
    assert len(bot_alert.sent) == 1


@pytest.mark.asyncio
async def test_kill_event_is_checked_and_records_one_incident(bot_alert):
    listener = build()
    payload = kill(MISMATCH_WEAPON)
    payload["initiator"] = {"type": "UNIT", "unit": {"id_": AI_UNIT}}
    await dispatch(listener, payload)

    inserts = _incidents(listener.apool)
    assert len(inserts) == 1, listener.apool.calls
    server_name, detector, severity, mission_time, incident_payload, detail = inserts[0][1]
    assert (server_name, detector, severity) == (SERVER, "injected_spawn", "critical")
    assert mission_time == pytest.approx(513.524)
    assert "has owner 5 but the initiator has owner 1" in detail
    assert incident_payload.obj["weapon_owner_byte"] == 5
    assert incident_payload.obj["initiator_owner_byte"] == 1
    assert incident_payload.obj["event"]["eventName"] == "S_EVENT_KILL"
    assert len(bot_alert.sent) == 1


@pytest.mark.asyncio
async def test_kill_with_the_same_weapon_id_after_shot_does_not_repeat(bot_alert):
    listener = build()
    await dispatch(listener, shot(MISMATCH_WEAPON))
    await dispatch(listener, kill(MISMATCH_WEAPON, t=515.0))
    assert len(_evidence(listener.apool)) == 1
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
    assert len(_evidence(listener.apool)) == 1
    assert len(bot_alert.sent) == 1


@pytest.mark.asyncio
async def test_an_aircraft_player_stays_covered_beside_a_ground_unit(bot_alert):
    listener = build()
    server = FakeServer([Spectator(), Pilot(), Tanker()])
    state = listener._state(server)
    state.sampling_sent = True
    samples = AnticheatEventListener.acSamples.callback
    await samples(listener, server, {
        "command": "acSamples", "t": 1.0, "rows": [], "ammo": [tank_ammo_block()]})
    await samples(listener, server, {
        "command": "acSamples", "t": 1.5, "rows": [],
        "ammo": [{"name": "Pilot", "uid": REAL_INITIATOR, "in_air": 0, "unit_category": 0,
                  "list": [{"typeName": "weapons.missiles.AIM_9X", "category": 4,
                            "count": 2}]}]})
    for index in range(3):
        await dispatch(listener, combined_arms_shot(TANK_WEAPON + index * 0x100), server)
        await dispatch(listener, {
            "eventName": "S_EVENT_SHOT", "time": 5.0 + index,
            "initiator": {"name": "Pilot", "type": "UNIT", "unit": {"id_": REAL_INITIATOR},
                          "category": 0, "unit_type": "FA-18C_hornet"},
            "weapon": {"name": "weapons.missiles.AIM_9X", "id": REAL_WEAPON},
        }, server)

    evidence = _evidence(listener.apool)
    assert len(evidence) == 1, listener.apool.calls
    assert evidence[0][1][1] == "unlimited_weapons"
    assert PLAYER_NAME not in str(evidence[0][1])
    flags = _flag_writes(listener.apool)
    assert len(flags) == 1 and flags[0][1][4] == "pilot-ucid"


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
    assert len(_evidence(listener.apool)) == 2
