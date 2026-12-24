"""Pins for the intercom/broadcasts channels on a single-node cluster.

A node with no peer in its ``all_nodes`` does not construct the two ``PubSub`` channels and does
not publish on them; ``start()``, ``switch()``, ``stop()`` and ``send_to_node()`` still work with
both channels ``None``. A cluster with a peer keeps both channels and routes an RPC to the peer
through ``intercom_channel.publish``.

The node and the pools are doubles: no database connection, no socket, no real ``PubSub``.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

try:
    import services.servicebus.service as service_module
    from services.servicebus.service import ServiceBus
except ImportError as ex:  # pragma: no cover - depends on the bot's deps being installed
    pytest.skip(f"the bot's core cannot be imported ({ex})", allow_module_level=True)


# --------------------------------------------------------------------------------------------- doubles


class _Cursor:
    async def fetchall(self):
        return []


class _Connection:
    async def execute(self, *args, **kwargs):
        return _Cursor()


class _ConnectionContext:
    async def __aenter__(self):
        return _Connection()

    async def __aexit__(self, *exc):
        return False


class _Pool:
    """The minimum an ``apool`` needs for the startup sweep: an async connection context."""

    def connection(self):
        return _ConnectionContext()


class _Transport:
    def close(self):
        pass


class _UdpServer:
    def __init__(self):
        self.message_queue: dict[str, asyncio.Queue] = {}
        self.transport = _Transport()


class _Node:
    """A node double carrying only what ``ServiceBus.__init__`` and the guarded paths read."""

    def __init__(self, name: str, config_dir: str, *, master: bool = True, peers: tuple[str, ...] = ()):
        self.name = name
        self.master = master
        self.pool = None
        self.apool = _Pool()
        self.config: dict = {}
        self.config_dir = config_dir
        self.bot_version = "9.0"
        self.instances: dict = {}
        self.locals: dict = {}
        self.guild_id = 1
        self.all_nodes: dict = {name: self}
        for peer in peers:
            self.all_nodes[peer] = object()

    def get_database_urls(self):
        return "postgresql://cpool", "postgresql://lpool"

    async def get_active_nodes(self):
        return []


class _FakePubSub:
    """A ``PubSub`` double recording every construction and call; it opens no connection."""

    created: list["_FakePubSub"] = []

    def __init__(self, node, name, url, handler):
        self.node = node
        self.name = name
        self.url = url
        self.handler = handler
        self.cleared = 0
        self.purged = 0
        self.closed = 0
        self.published: list[dict] = []
        self.subscribed = False
        type(self).created.append(self)

    async def clear(self):
        self.cleared += 1

    async def purge(self):
        self.purged += 1

    async def close(self):
        self.closed += 1

    async def publish(self, data):
        self.published.append(data)

    async def subscribe(self):
        self.subscribed = True

    def observe_task(self, task):
        return task


# --------------------------------------------------------------------------------------------- helpers


def _patch_pubsub(monkeypatch) -> list[_FakePubSub]:
    """Replace the module-level ``PubSub`` with a fresh recording class; return its constructed list."""
    created: list[_FakePubSub] = []

    class RecordingPubSub(_FakePubSub):
        pass

    RecordingPubSub.created = created
    monkeypatch.setattr(service_module, "PubSub", RecordingPubSub)
    return created


def _patch_start_side_effects(monkeypatch) -> None:
    """Keep ``start()`` off sockets, threads-to-bot waits and the listen-port probe."""
    async def _fake_udp_listener(self):
        self.udp_server = _UdpServer()

    async def _fake_wait_for_bot(self):
        return None

    monkeypatch.setattr(ServiceBus, "_assert_listen_port_free", lambda self: None)
    monkeypatch.setattr(ServiceBus, "start_udp_listener", _fake_udp_listener)
    monkeypatch.setattr(ServiceBus, "_wait_for_bot", _fake_wait_for_bot)


def _new_bus(node: _Node) -> ServiceBus:
    bus = ServiceBus(node)
    bus._in_registry_cascade = True
    return bus


# --------------------------------------------------------------------------------------------- pins


@pytest.mark.asyncio
async def test_single_node_constructs_no_pubsub_and_keeps_both_channels_none(monkeypatch, tmp_path):
    created = _patch_pubsub(monkeypatch)
    _patch_start_side_effects(monkeypatch)
    node = _Node("LOCAL", str(tmp_path / "config"))

    bus = _new_bus(node)

    assert created == [], f"a single-node cluster must construct no PubSub, got {[c.name for c in created]}"
    assert bus.intercom_channel is None
    assert bus.broadcasts_channel is None

    await bus.start()
    await asyncio.sleep(0)

    assert created == [], f"starting a single-node cluster must construct no PubSub, got {[c.name for c in created]}"
    assert bus.intercom_channel is None
    assert bus.broadcasts_channel is None
    await bus.stop()


@pytest.mark.asyncio
async def test_none_channels_leave_start_switch_stop_and_send_working(monkeypatch, tmp_path):
    created = _patch_pubsub(monkeypatch)
    _patch_start_side_effects(monkeypatch)
    node = _Node("LOCAL", str(tmp_path / "config"))
    bus = _new_bus(node)

    await bus.start()
    await asyncio.sleep(0)

    handled: list[dict] = []

    async def record_rpc(data: dict):
        handled.append(data)

    bus.handle_rpc = record_rpc

    # master RPC to itself goes direct to handle_rpc
    rpc = {"command": "rpc", "service": "Probe", "method": "ping", "params": {}}
    await bus.send_to_node(rpc)
    assert handled == [rpc], "a master RPC to itself must reach handle_rpc"

    # non-RPC broadcast goes to the UDP queue
    bus.udp_server.message_queue["S1"] = asyncio.Queue()
    event = {"command": "onMissionStart", "server_name": "S1"}
    await bus.send_to_node(event)
    assert bus.udp_server.message_queue["S1"].get_nowait() == event

    # publish branches are guarded: no channel, no exception
    await bus.send_to_node(rpc, node="GHOST")
    node.master = False
    await bus.send_to_node(rpc)
    node.master = True

    # switch to master exercises the purge guard on a channels-less bus
    node.master = False
    await bus.switch(True)
    await asyncio.sleep(0)

    await bus.stop()

    assert created == []
    assert bus.intercom_channel is None
    assert bus.broadcasts_channel is None


@pytest.mark.asyncio
async def test_two_node_cluster_constructs_channels_and_peer_rpc_publishes_on_intercom(
        monkeypatch, tmp_path):
    created = _patch_pubsub(monkeypatch)
    node = _Node("LOCAL", str(tmp_path / "config"), peers=("PEER",))

    bus = _new_bus(node)

    assert [c.name for c in created] == ["intercom", "broadcasts"]
    assert bus.intercom_channel is created[0]
    assert bus.broadcasts_channel is created[1]
    assert created[0].url == "postgresql://cpool"
    assert created[1].url == "postgresql://lpool"

    rpc = {"command": "rpc", "service": "Probe", "method": "ping", "params": {}}
    await bus.send_to_node(rpc, node="PEER")

    assert len(created[0].published) == 1
    assert created[0].published[0]["node"] == "PEER"
    assert created[0].published[0]["guild_id"] == 1
    assert created[1].published == []

    event = {"command": "onMissionStart", "server_name": "S1"}
    await bus.send_to_node(event, node="PEER")
    assert len(created[1].published) == 1
    assert created[1].published[0]["node"] == "PEER"


@pytest.mark.asyncio
async def test_info_line_is_emitted_only_for_the_single_node_cluster(
        monkeypatch, tmp_path, caplog):
    _patch_pubsub(monkeypatch)
    _patch_start_side_effects(monkeypatch)

    single = _new_bus(_Node("LOCAL", str(tmp_path / "single")))
    with caplog.at_level(logging.INFO, logger=single.log.name):
        await single.start()
        await asyncio.sleep(0)
    await single.stop()

    single_lines = [r.getMessage() for r in caplog.records
                    if r.name == single.log.name and "not started" in r.getMessage()]
    assert len(single_lines) == 1, f"expected one INFO line, got {single_lines}"
    line = single_lines[0].lower()
    assert "single-node cluster" in line
    assert "intercom/broadcasts" in line
    assert "not started" in line

    caplog.clear()
    paired = _new_bus(_Node("LOCAL", str(tmp_path / "paired"), peers=("PEER",)))
    with caplog.at_level(logging.INFO, logger=paired.log.name):
        await paired.start()
        await asyncio.sleep(0)
    await paired.stop()

    paired_lines = [r.getMessage() for r in caplog.records
                    if r.name == paired.log.name and "not started" in r.getMessage()]
    assert paired_lines == [], f"a two-node cluster must not report skipped channels, got {paired_lines}"
