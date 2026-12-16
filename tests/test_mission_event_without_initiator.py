"""Mission events that carry no ``initiator`` must cost the plugin nothing.

DCS raises ``S_EVENT_BIRTH`` for an object created outside the mission and sometimes sends the payload
without an ``initiator`` key at all. A handler that indexes ``data['initiator']`` raises ``KeyError``,
the core logs it and the event is lost. Every handler therefore reads the initiator defensively and
returns before any lookup; a payload that *does* name an initiator must still reach the player lookup.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

from plugins.competitive.listener import CompetitiveListener, GLOBAL_MATCH_ID
from plugins.gamemaster.listener import GameMasterEventListener
from plugins.greenieboard.listener import GreenieBoardEventListener
from plugins.missionstats.listener import MissionStatisticsEventListener
from plugins.mission.listener import MissionEventListener
from plugins.motd.listener import MOTDListener
from plugins.slotblocking.listener import SlotBlockingListener
from plugins.tournament.listener import TournamentEventListener

SERVER = "CVW-66 Main Server"
PLAYER_NAME = "203 | 5kid"

# The payload the field bot logged for the offending event.
NO_INITIATOR = {
    "time": 513.524, "channel": "-1", "id": 15,
    "eventName": "S_EVENT_BIRTH", "command": "onMissionEvent",
}


class Player:
    def __init__(self, name=PLAYER_NAME, sub_slot=0):
        self.ucid = "abc123"
        self.name = name
        self.sub_slot = sub_slot
        self.unit_id = None
        self.unit_type = "FA-18C_hornet"


class Server:
    """Records each lookup, so a handler that never reached one is visible."""

    name = SERVER
    mission_id = 42
    channels = {}
    current_mission = None

    def __init__(self, player=None):
        self.player = player
        self.lookups = []

    def get_player(self, **kwargs):
        self.lookups.append(kwargs)
        return self.player

    def get_active_players(self):
        return [self.player] if self.player else []


class Plugin:
    def __init__(self, config):
        self.config = config

    def get_config(self, server=None, **kwargs):
        return self.config


def build(cls, config=None, **attrs):
    listener = object.__new__(cls)
    listener.plugin = Plugin(config or {})
    listener.log = logging.getLogger("test.mission_event_without_initiator")
    for key, value in attrs.items():
        setattr(listener, key, value)
    return listener


def dispatch(cls, listener, server, data):
    """Drive the shipped callback: ``onMissionEvent`` is an ``Event`` wrapper."""
    return cls.onMissionEvent.callback(listener, server, data)


# --------------------------------------------------------------------------- gamemaster

@pytest.mark.asyncio
async def test_gamemaster_ignores_a_birth_without_initiator():
    listener = build(GameMasterEventListener)
    sent = []
    listener.send_player_message = sent.append
    server = Server(Player())

    await dispatch(GameMasterEventListener, listener, server, dict(NO_INITIATOR))

    assert server.lookups == []
    assert sent == []


@pytest.mark.asyncio
async def test_gamemaster_still_announces_on_a_named_birth():
    listener = build(GameMasterEventListener)
    sent = []

    async def record(player):
        sent.append(player)

    listener.send_player_message = record
    server = Server(Player())

    await dispatch(GameMasterEventListener, listener, server,
                   {**NO_INITIATOR, "initiator": {"name": PLAYER_NAME}})
    await asyncio.sleep(0)

    assert server.lookups == [{"name": PLAYER_NAME, "active": True}]
    assert len(sent) == 1


# --------------------------------------------------------------------------- competitive

@pytest.mark.asyncio
async def test_competitive_ignores_a_birth_without_initiator():
    listener = build(CompetitiveListener, {"join_on": "birth"})
    added = []

    async def record(server, data):
        added.append(data)

    listener._addPlayerToMatch = record
    server = Server(Player())

    await dispatch(CompetitiveListener, listener, server, dict(NO_INITIATOR))

    assert server.lookups == []
    assert added == []


@pytest.mark.asyncio
async def test_competitive_still_enrols_a_named_birth():
    listener = build(CompetitiveListener, {"join_on": "birth"})
    added = []

    async def record(server, data):
        added.append(data)

    listener._addPlayerToMatch = record

    await dispatch(CompetitiveListener, listener, Server(Player()),
                   {**NO_INITIATOR, "initiator": {"name": PLAYER_NAME}})
    await asyncio.sleep(0)

    assert added == [{"player_name": PLAYER_NAME, "match_id": GLOBAL_MATCH_ID}]


# --------------------------------------------------------------------------- motd

@pytest.mark.asyncio
async def test_motd_ignores_a_birth_without_initiator():
    listener = build(MOTDListener, {"on_birth": {"messages": []}})
    births = []

    async def record(config, server, player):
        births.append(player)
        return None, None

    listener.on_birth = record
    server = Server(Player())

    await dispatch(MOTDListener, listener, server, dict(NO_INITIATOR))

    assert server.lookups == []
    assert births == []


@pytest.mark.asyncio
async def test_motd_still_reads_the_message_of_a_named_birth():
    listener = build(MOTDListener, {"on_birth": {"messages": []}})
    births = []

    async def record(config, server, player):
        births.append(player)
        return None, None

    listener.on_birth = record
    server = Server(Player())

    await dispatch(MOTDListener, listener, server,
                   {**NO_INITIATOR, "initiator": {"name": PLAYER_NAME}})
    await asyncio.sleep(0)

    assert server.lookups == [{"name": PLAYER_NAME, "active": True}]
    assert len(births) == 1


# --------------------------------------------------------------------------- slotblocking

@pytest.mark.asyncio
async def test_slotblocking_ignores_a_birth_without_initiator():
    listener = build(SlotBlockingListener, {"payback": False})
    charged = []

    async def record(server, player, **kwargs):
        charged.append(player)

    listener._pay_for_plane = record
    server = Server(Player())

    await dispatch(SlotBlockingListener, listener, server, dict(NO_INITIATOR))

    assert server.lookups == []
    assert charged == []


@pytest.mark.asyncio
async def test_slotblocking_still_charges_a_named_birth():
    listener = build(SlotBlockingListener, {"payback": False})
    charged = []

    async def record(server, player, **kwargs):
        charged.append(player)

    listener._pay_for_plane = record
    server = Server(Player())

    await dispatch(SlotBlockingListener, listener, server,
                   {**NO_INITIATOR, "initiator": {"name": PLAYER_NAME}})
    await asyncio.sleep(0)

    assert server.lookups == [{"name": PLAYER_NAME, "active": True}]
    assert len(charged) == 1


# --------------------------------------------------------------------------- missionstats

def birth_payload():
    """The birth row a real server sends, with every field the handler reads."""
    return {
        "time": 513.524, "channel": "-1", "id": 15, "command": "onMissionEvent",
        "eventName": "S_EVENT_BIRTH", "server_name": SERVER,
        "initiator": {
            "type": "UNIT", "group_name": "VFA-166_WOLF2", "in_air": True,
            "unit": {"id_": 16777477}, "coalition": 2, "unit_name": "WOLF2-3",
            "name": PLAYER_NAME, "unit_type": "FA-18C_hornet", "life": 1, "category": 0,
        },
    }


def missionstats_listener():
    listener = build(MissionStatisticsEventListener, {"persistence": False})
    listener.mission_stats = {SERVER: {"coalitions": {"RED": {}, "BLUE": {}}}}
    listener.update = {}
    return listener


@pytest.mark.asyncio
async def test_missionstats_ignores_a_birth_without_initiator():
    listener = missionstats_listener()
    server = Server(Player())

    await dispatch(MissionStatisticsEventListener, listener, server,
                   {"eventName": "S_EVENT_BIRTH", "server_name": SERVER})

    assert server.lookups == []
    assert listener.update == {}


@pytest.mark.asyncio
async def test_missionstats_still_records_a_named_birth():
    listener = missionstats_listener()
    player = Player()
    server = Server(player)

    await dispatch(MissionStatisticsEventListener, listener, server, birth_payload())

    assert server.lookups == [{"name": PLAYER_NAME}]
    assert player.unit_id == 16777477
    assert listener.mission_stats[SERVER]["coalitions"]["BLUE"]["units"] == {"Airplanes": ["WOLF2-3"]}
    assert listener.update == {SERVER: True}


# --------------------------------------------------------------------------- tournament

@pytest.mark.asyncio
async def test_tournament_ignores_a_birth_without_initiator():
    listener = build(TournamentEventListener, {}, tournaments={}, round_started={SERVER: True})
    server = Server(Player())

    await dispatch(TournamentEventListener, listener, server, dict(NO_INITIATOR))

    assert server.lookups == []


@pytest.mark.asyncio
async def test_tournament_still_looks_up_a_named_birth():
    listener = build(TournamentEventListener, {}, tournaments={SERVER: {"num_players": 1}},
                     round_started={SERVER: True})
    server = Server(Player(sub_slot=1))

    await dispatch(TournamentEventListener, listener, server,
                   {**NO_INITIATOR, "initiator": {"name": PLAYER_NAME}})

    assert server.lookups == [{"name": PLAYER_NAME}]


# --------------------------------------------------------------------------- greenieboard

@pytest.mark.asyncio
async def test_greenieboard_ignores_a_mission_event_without_initiator():
    listener = build(GreenieBoardEventListener, {})
    server = Server(Player())

    await dispatch(GreenieBoardEventListener, listener, server, dict(NO_INITIATOR))

    assert server.lookups == []


@pytest.mark.asyncio
async def test_greenieboard_still_looks_up_a_named_mission_event():
    listener = build(GreenieBoardEventListener, {})
    server = Server(None)

    await dispatch(GreenieBoardEventListener, listener, server,
                   {**NO_INITIATOR, "initiator": {"name": PLAYER_NAME}})

    assert server.lookups == [{"name": PLAYER_NAME}]


# --------------------------------------------------------------------------- mission

@pytest.mark.asyncio
async def test_mission_birth_without_initiator_never_reaches_the_menu():
    """``mission`` resolves the player through ``data.get``; the one index further down is unreachable."""
    listener = build(MissionEventListener)
    server = Server(None)

    await dispatch(MissionEventListener, listener, server, dict(NO_INITIATOR))

    assert server.lookups == [{"name": None, "active": True}], "the lookup ran with no name"