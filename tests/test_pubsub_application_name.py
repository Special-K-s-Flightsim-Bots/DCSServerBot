"""Pins for the application_name every PubSub channel connection is opened with.

An operator reading ``pg_stat_activity`` must be able to attribute each PubSub connection to its
node and channel: the DDL connection, the LISTEN subscriber, the read worker, the write worker and
the two maintenance connections (``clear`` and ``purge``). The connections are doubles: no database,
no socket.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

try:
    import core.pubsub as pubsub_module
    from core.pubsub import PubSub
except ImportError as ex:  # pragma: no cover - depends on the bot's deps being installed
    pytest.skip(f"the bot's core cannot be imported ({ex})", allow_module_level=True)

URL = "postgresql://user:secret@localhost/db"


# --------------------------------------------------------------------------------------------- doubles


class _Stop(Exception):
    """Ends a loop after its first connection attempt so the test sees the connect arguments."""


class _SyncConnection:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args, **kwargs):
        return None


class _AsyncConnection:
    def __init__(self, raise_on_enter: bool = False):
        self._raise_on_enter = raise_on_enter

    async def __aenter__(self):
        if self._raise_on_enter:
            raise _Stop()
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, *args, **kwargs):
        return None


def _record_sync_connect(calls: list):
    def connect(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return _SyncConnection()
    return connect


def _record_async_connect(calls: list, stop: bool = True):
    async def connect(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        if stop:
            raise _Stop()
        return _AsyncConnection()
    return connect


def _pubsub(node_name: str = "NODE1", channel: str = "intercom") -> PubSub:
    """An instance assembled without ``__init__``: no DDL, no workers, no connection."""
    pubsub = object.__new__(PubSub)
    pubsub.node = SimpleNamespace(name=node_name, master=False, guild_id=1)
    pubsub.name = channel
    pubsub.url = URL
    pubsub.log = logging.getLogger("test_pubsub_application_name")
    pubsub.handler = lambda data: None
    pubsub.read_queue = asyncio.Queue()
    pubsub.write_queue = asyncio.Queue()
    pubsub._stop_event = asyncio.Event()
    return pubsub


# --------------------------------------------------------------------------------------------- pins


def test_create_table_names_the_connection(monkeypatch):
    calls: list = []
    monkeypatch.setattr(pubsub_module, "Connection", SimpleNamespace(connect=_record_sync_connect(calls)))

    _pubsub("NODE1", "intercom").create_table()

    assert len(calls) == 1
    assert calls[0]["args"] == (URL,)
    assert calls[0]["kwargs"] == {
        "autocommit": True,
        "application_name": "DCSSB:NODE1/PubSub:intercom",
    }


def test_subscriber_names_the_connection(monkeypatch):
    calls: list = []
    monkeypatch.setattr(pubsub_module, "AsyncConnection",
                        SimpleNamespace(connect=_record_async_connect(calls)))

    with pytest.raises(_Stop):
        asyncio.run(_pubsub("NODE1", "intercom").subscribe())

    assert calls[0]["args"] == (URL,)
    assert calls[0]["kwargs"] == {
        "autocommit": True,
        "application_name": "DCSSB:NODE1/PubSub:intercom",
    }


def test_read_worker_names_the_connection(monkeypatch):
    calls: list = []
    monkeypatch.setattr(pubsub_module, "AsyncConnection",
                        SimpleNamespace(connect=_record_async_connect(calls)))

    with pytest.raises(_Stop):
        asyncio.run(_pubsub("NODE1", "broadcasts")._process_read())

    assert calls[0]["args"] == (URL,)
    assert calls[0]["kwargs"] == {
        "autocommit": True,
        "application_name": "DCSSB:NODE1/PubSub:broadcasts",
    }


def test_write_worker_names_the_connection(monkeypatch):
    calls: list = []
    monkeypatch.setattr(pubsub_module, "AsyncConnection",
                        SimpleNamespace(connect=_record_async_connect(calls)))

    with pytest.raises(_Stop):
        asyncio.run(_pubsub("NODE1", "punish")._process_write())

    assert calls[0]["args"] == (URL,)
    assert calls[0]["kwargs"] == {
        "autocommit": True,
        "application_name": "DCSSB:NODE1/PubSub:punish",
    }


@pytest.mark.parametrize("method", ["clear", "purge"])
def test_maintenance_connections_name_the_connection(monkeypatch, method):
    calls: list = []
    monkeypatch.setattr(pubsub_module, "AsyncConnection",
                        SimpleNamespace(connect=_record_async_connect(calls, stop=False)))

    asyncio.run(getattr(_pubsub("NODE1", "intercom"), method)())

    assert calls[0]["args"] == (URL,)
    assert calls[0]["kwargs"] == {
        "autocommit": True,
        "application_name": "DCSSB:NODE1/PubSub:intercom",
    }


def test_a_long_node_name_keeps_the_channel_within_63_bytes():
    calls: list = []
    original = pubsub_module.Connection
    pubsub_module.Connection = SimpleNamespace(connect=_record_sync_connect(calls))
    try:
        _pubsub("N" * 100, "intercom").create_table()
    finally:
        pubsub_module.Connection = original

    name = calls[0]["kwargs"]["application_name"]
    # "DCSSB:" (6) + 41 node bytes + "/PubSub:intercom" (16) = 63 bytes.
    assert name == "DCSSB:" + "N" * 41 + "/PubSub:intercom"
    assert len(name.encode("utf-8")) == 63
    assert name.endswith("/PubSub:intercom")


def test_a_long_multibyte_node_name_yields_valid_utf8_within_63_bytes(monkeypatch):
    calls: list = []
    monkeypatch.setattr(pubsub_module, "Connection", SimpleNamespace(connect=_record_sync_connect(calls)))

    _pubsub("ü" * 100, "broadcasts").create_table()

    name = calls[0]["kwargs"]["application_name"]
    assert len(name.encode("utf-8")) <= 63
    assert name.endswith("/PubSub:broadcasts")
    assert "ü" * 100 not in name
