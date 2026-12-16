"""Pins for the answer an RPC must send back when this node does not hold its target object.

A caller inside ``send_to_node_sync`` waits on a future. When the target object is missing, the
answering node used to return without publishing anything, so the caller waited out its full
timeout. The pins count the actual ``send_to_node`` calls: exactly one reply on the miss path when
the message carries a ``sync-`` channel, exactly one on the success path, and nothing at all
without a ``sync-`` channel.
"""
from __future__ import annotations

import logging
from typing import Any

import pytest

try:
    from services.servicebus.service import ServiceBus
except ImportError as ex:  # pragma: no cover - depends on the bot's deps being installed
    pytest.skip(f"the bot's core cannot be imported ({ex})", allow_module_level=True)


# --------------------------------------------------------------------------------------------- doubles


class NodeDouble:
    """The node object of the answering process."""

    def __init__(self, name: str, *, master: bool = True):
        self.name = name
        self.master = master


class KnownServer:
    """A server object that answers one method; the control case runs through it."""

    async def get_mission(self) -> str:
        return "mission-answer"


class RecordingBus:
    """A ``ServiceBus`` carrying only the state ``handle_rpc`` reads, recording every send."""

    def __init__(self, servers: dict[str, Any] | None = None):
        bus = ServiceBus.__new__(ServiceBus)
        bus.node = NodeDouble("LOCAL")
        bus.servers = dict(servers or {})
        bus.log = logging.getLogger("test.servicebus.handle_rpc")
        bus.sent: list[dict[str, Any]] = []

        async def send_to_node(data: dict, *, node: Any = None) -> None:
            bus.sent.append({"message": data, "node": node})

        bus.send_to_node = send_to_node
        self.bus = bus

    async def handle(self, data: dict) -> None:
        await self.bus.handle_rpc(data)

    @property
    def sent(self) -> list[dict[str, Any]]:
        return self.bus.sent


# --------------------------------------------------------------------------------------------- pins


@pytest.mark.asyncio
async def test_sync_rpc_for_unknown_server_is_answered_exactly_once():
    bus = RecordingBus(servers={})
    data = {
        "command": "rpc",
        "object": "Server",
        "server_name": "MY-SERVER",
        "method": "getMission",
        "channel": "sync-unknown-object",
        "node": "MASTER",
    }
    await bus.handle(data)

    assert len(bus.sent) == 1, f"expected exactly one reply, got {bus.sent}"
    reply = bus.sent[0]["message"]
    assert reply["command"] == "rpc"
    assert reply["method"] == "getMission"
    assert reply["channel"] == "sync-unknown-object"
    assert reply["return"] is None
    assert reply["exception"], "the miss reply must carry a serialised exception"
    assert reply["exception"]["message"], "the exception must name the cause"
    assert "MY-SERVER" in reply["exception"]["message"]
    assert "Server" in reply["exception"]["message"]


@pytest.mark.asyncio
async def test_sync_rpc_for_unknown_service_is_answered_exactly_once():
    bus = RecordingBus()
    data = {
        "command": "rpc",
        "service": "NoSuchService",
        "method": "anything",
        "channel": "sync-unknown-service",
        "node": "MASTER",
    }
    await bus.handle(data)

    assert len(bus.sent) == 1, f"expected exactly one reply, got {bus.sent}"
    reply = bus.sent[0]["message"]
    assert reply["channel"] == "sync-unknown-service"
    assert reply["return"] is None
    assert "NoSuchService" in reply["exception"]["message"]


@pytest.mark.asyncio
async def test_sync_rpc_for_known_object_answers_without_exception():
    """Control: the success path stays one reply carrying the return value and no exception key."""
    bus = RecordingBus(servers={"MY-SERVER": KnownServer()})
    data = {
        "command": "rpc",
        "object": "Server",
        "server_name": "MY-SERVER",
        "method": "get_mission",
        "channel": "sync-known-object",
        "node": "MASTER",
    }
    await bus.handle(data)

    assert len(bus.sent) == 1, f"expected exactly one reply, got {bus.sent}"
    reply = bus.sent[0]["message"]
    assert reply["command"] == "rpc"
    assert reply["method"] == "get_mission"
    assert reply["channel"] == "sync-known-object"
    assert reply["return"] == "mission-answer"
    assert "exception" not in reply


@pytest.mark.asyncio
async def test_rpc_without_sync_channel_for_unknown_object_publishes_nothing():
    bus = RecordingBus(servers={})
    data = {
        "command": "rpc",
        "object": "Server",
        "server_name": "MY-SERVER",
        "method": "getMission",
        "node": "MASTER",
    }
    await bus.handle(data)

    assert bus.sent == [], f"nothing is waiting on a message without a sync channel, got {bus.sent}"
