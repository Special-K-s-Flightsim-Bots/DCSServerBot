"""The player registry: one live record per callsign, one owner per DCS net id.

Regression for the false friendly-fire of 2026-12-13 20:30:46: a departed pilot's record still
carried net id 2, a later pilot was issued 2, and the synthetic kill the punishment plugin builds
resolved its victim **by name** while the punishment itself resolved `arg4` **by id** — two
different players, so a clean cross-coalition kill became a teamkill against a bystander.

Every assertion here drives the shipped bodies (``Server.add_player`` / ``remove_player`` /
``register_player_id`` / ``evict_name_collision`` / ``get_player``, ``Player.update`` and
``PunishmentEventListener._give_kill``) on lightweight stubs: no ``Server``/``Player``/bot
instantiation and no database, but no re-implementation either. The live entry points — plugin
load, event dispatch, bot boot — are NOT covered here.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from core.data.const import Coalition, Side
from core.data.player import Player
from core.data.server import Server
from plugins.punishment.listener import PunishmentEventListener

LOG = logging.getLogger("test.player_identity")


class StubServer:
    """Only the collections the registry methods touch, with the real methods bound."""

    add_player = Server.add_player
    remove_player = Server.remove_player
    register_player_id = Server.register_player_id
    evict_name_collision = Server.evict_name_collision
    get_player = Server.get_player

    def __init__(self):
        self.name = "Test Server"
        self.players: dict[str, SimpleNamespace] = {}
        self.players_by_id: dict[int, SimpleNamespace] = {}
        self.log = LOG
        self.chat: list[str] = []

    async def sendChatMessage(self, coalition, message):  # noqa: N802 - DCS command name
        self.chat.append(message)


def player(ucid: str, id: int, name: str, *, side: Side = Side.RED, unit_type: str = 'J-11A',
           active: bool = True, connected: bool = True) -> SimpleNamespace:
    return SimpleNamespace(ucid=ucid, id=id, name=name, side=side, unit_type=unit_type,
                           active=active, connected=connected)


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 1. a callsign belongs to one pilot


def test_a_new_pilot_with_a_known_callsign_drops_the_departed_record():
    """Without this the older record wins the name lookup and a later event names the wrong pilot."""
    server = StubServer()
    old_snake = player('ucid-old', 2, 'Snake', connected=False)
    server.add_player(old_snake)
    new_snake = player('ucid-new', 35, 'Snake', connected=False)
    server.add_player(new_snake)

    assert server.get_player(name='Snake') is new_snake
    assert 'ucid-old' not in server.players


def test_dropping_a_record_also_drops_every_id_it_held():
    """A record half-removed still shadows a net id — the eviction must empty both maps."""
    server = StubServer()
    old_snake = player('ucid-old', 2, 'Snake', connected=False)
    server.add_player(old_snake)
    server.players_by_id[77] = old_snake  # a stale key the old code never pruned
    server.add_player(player('ucid-new', 35, 'Snake', connected=False))

    assert 2 not in server.players_by_id
    assert 77 not in server.players_by_id


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 2. a net id has one owner


def test_a_reissued_id_belongs_to_its_new_holder_and_the_old_one_stays_findable():
    """DCS reissues a freed id: the departing pilot must stay reachable by ucid for a pending kill."""
    server = StubServer()
    snake = player('ucid-snake', 2, 'Snake', connected=False)
    server.add_player(snake)
    gun = player('ucid-gun', 2, 'GUN YAW DEMON', side=Side.BLUE, unit_type='F-15C')
    server.add_player(gun)

    assert server.get_player(id=2) is gun
    assert server.get_player(ucid='ucid-snake') is snake


class _FakePool:
    def connection(self):
        return _FakeConnContext()


class _FakeConnContext:
    async def __aenter__(self):
        return _FakeConn()

    async def __aexit__(self, *exc_info):
        return False


class _FakeConn:
    async def execute(self, *_args, **_kwargs):
        return None


def _update_stub(server: StubServer, ucid: str, id: int, name: str) -> SimpleNamespace:
    return SimpleNamespace(server=server, apool=_FakePool(), ucid=ucid, id=id, name=name)


def test_update_releases_the_id_it_held_before():
    """A reconnect moves a pilot to a new net id; the old key must not keep answering for him."""
    server = StubServer()
    stub = _update_stub(server, 'ucid-snake', 27, 'Snake')
    server.players_by_id[27] = stub

    asyncio.run(Player.update(stub, {'id': 35}))

    assert stub.id == 35
    assert server.players_by_id == {35: stub}


def test_update_leaves_an_id_that_someone_else_has_claimed():
    """If another pilot holds the old id now, that mapping is the correct one and must survive."""
    server = StubServer()
    other = player('ucid-other', 27, 'Other')
    stub = _update_stub(server, 'ucid-snake', 27, 'Snake')
    server.players_by_id[27] = other

    asyncio.run(Player.update(stub, {'id': 35}))

    assert server.players_by_id == {27: other, 35: stub}


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 3. the synthetic kill names the victim by ucid, not by name or id


class _FakeBus:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_to_node(self, data: dict):
        self.sent.append(data)


def _listener_stub() -> SimpleNamespace:
    return SimpleNamespace(bus=_FakeBus(), awaiting_task={}, log=LOG)


#: The stored S_EVENT_HIT of the incident: cdzn (BLUE, F/A-18C) shot the RED J-11A "Snake".
STORED_HIT = {
    "eventName": "S_EVENT_HIT",
    "initiator": {"name": "cdzn", "coalition": 2, "unit_type": "FA-18C_hornet", "category": 0},
    "target": {"name": "Snake", "coalition": 1, "unit_type": "J-11A", "category": 0},
    "weapon": {"name": "AIM_120C"},
}


def test_the_kill_is_built_from_the_victims_ucid():
    """The incident: his net id was gone, a bystander held it, and the name lookup was not enough."""
    server = StubServer()
    server.add_player(player('ucid-cdzn', 13, 'cdzn', side=Side.BLUE, unit_type='FA-18C_hornet'))
    snake = player('ucid-snake', 35, 'Snake', connected=False)
    server.add_player(snake)
    server.add_player(player('ucid-gun', 2, 'GUN YAW DEMON', side=Side.BLUE, unit_type='F-15C'))

    listener = _listener_stub()
    asyncio.run(PunishmentEventListener._give_kill(listener, server, dict(STORED_HIT), 'ucid-snake'))

    kill = [m for m in listener.bus.sent if m.get('command') == 'onGameEvent'][0]
    assert (kill['arg1'], kill['arg4']) == (13, 35)
    assert kill['arg4'] != 2                     # the id a bystander had taken
    assert kill['arg3'] != kill['arg6']          # not a teamkill: BLUE killed RED
    assert server.get_player(id=kill['arg4']).side == Side.RED


def test_the_victim_is_identified_by_ucid_even_when_his_callsign_was_taken():
    """The lookup must not go through the name: another pilot on the same callsign is a bystander.

    The impostor is inserted first on purpose — a name lookup returns the first match in insertion
    order, which is exactly how the bystander got picked in the incident.
    """
    server = StubServer()
    server.players['ucid-gun'] = player('ucid-gun', 2, 'Snake', side=Side.BLUE, unit_type='F-15C')
    server.players_by_id[2] = server.players['ucid-gun']
    server.add_player(player('ucid-cdzn', 13, 'cdzn', side=Side.BLUE, unit_type='FA-18C_hornet'))
    victim = player('ucid-snake', 35, 'Snake', connected=False)
    server.players['ucid-snake'] = victim
    server.players_by_id[35] = victim

    listener = _listener_stub()
    asyncio.run(PunishmentEventListener._give_kill(listener, server, dict(STORED_HIT), 'ucid-snake'))

    kill = [m for m in listener.bus.sent if m.get('command') == 'onGameEvent'][0]
    assert kill['arg4'] == 35
    assert server.get_player(id=kill['arg4']).side == Side.RED


def test_the_kill_carries_no_victim_once_his_record_is_gone():
    """Eviction is allowed to lose a departed pilot: the kill is then credited without one.

    ``arg4 = -1`` is what keeps the punishment plugin from opening a friendly-fire window: it
    cannot resolve a victim, so the teamkill branch cannot fire.
    """
    server = StubServer()
    server.add_player(player('ucid-cdzn', 13, 'cdzn', side=Side.BLUE, unit_type='FA-18C_hornet'))
    server.add_player(player('ucid-gun', 2, 'GUN YAW DEMON', side=Side.BLUE, unit_type='F-15C'))

    listener = _listener_stub()
    asyncio.run(PunishmentEventListener._give_kill(listener, server, dict(STORED_HIT), 'ucid-snake'))

    kill = [m for m in listener.bus.sent if m.get('command') == 'onGameEvent'][0]
    assert kill['arg4'] == -1
    assert server.get_player(id=kill['arg4']) is None


def test_the_chat_line_still_names_a_victim_whose_record_is_gone():
    """A departed pilot must not be reported to the server as an AI kill."""
    server = StubServer()
    server.add_player(player('ucid-cdzn', 13, 'cdzn', side=Side.BLUE, unit_type='FA-18C_hornet'))

    listener = _listener_stub()
    asyncio.run(PunishmentEventListener._give_kill(listener, server, dict(STORED_HIT), 'ucid-snake'))

    assert server.chat == [
        "BLUE player cdzn in FA-18C_hornet killed RED player Snake in J-11A with AIM_120C."
    ]
