"""Mission-list writes while DCS is up go through the cache, never the settings file.

``serverSettings.lua`` is DCS's own while its process is up: the Lua mission handlers save it
themselves, so a bot write after the reply races DCS's own ``os.replace`` (``WinError 5`` on
Windows). The live branches therefore update the bot cache through ``set_cached`` (no file write),
the offline branches keep writing the file, and ``write_file`` is a no-op when the serialised bytes
already match the file on disk.

``ServerImpl`` is driven UNBOUND against a double that binds only what the methods touch.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import types

from functools import reduce

import pytest

import luadata

from core import Status
from core.data.impl.serverimpl import ServerImpl
from core.utils.helper import RemoteSettingsDict, SettingsDict

DCS_STATES = (Status.STOPPED, Status.PAUSED, Status.RUNNING)


class CacheSettings(dict):
    """Records file-writing assignments and cache-only assignments separately."""

    def __init__(self, **entries):
        super().__init__(**entries)
        self.writes: list[tuple[str, object]] = []
        self.cached: list[tuple[str, object]] = []

    def __setitem__(self, key, value):
        self.writes.append((key, value))
        super().__setitem__(key, value)

    def set_cached(self, key, value):
        self.cached.append((key, value))
        super().__setitem__(key, value)


class DcsSync:
    """The awaited DCS reply: it mutates the list the way the Lua handler does and answers it."""

    def __init__(self, settings: CacheSettings, reply_index: int | None = None):
        self.settings = settings
        self.reply_index = reply_index
        self.messages: list[dict] = []

    async def __call__(self, message: dict) -> dict:
        self.messages.append(message)
        command = message["command"]
        missions = list(self.settings["missionList"])
        if command == "deleteMission":
            index = int(message["id"]) - 1
            missions = missions[:index] + missions[index + 1:]
            reply = {"missionList": missions}
            if self.reply_index is not None:
                reply["listStartIndex"] = self.reply_index
            return reply
        if command == "addMission":
            missions.append(message["path"])
            return {"missionList": missions}
        if command == "replaceMission":
            index = int(message["index"]) - 1
            missions[index] = message["path"]
            return {"missionList": missions}
        return {}


def server(status, missions=("A.miz", "B.miz", "C.miz"), start=1, *, reply_index=None):
    settings = CacheSettings(missionList=list(missions), listStartIndex=start, current=start)
    sync = DcsSync(settings, reply_index)
    dcs_calls: list[dict] = []
    set_start_calls: list[int] = []

    async def send_to_dcs(message):
        dcs_calls.append(message)

    async def get_mission_list():
        return list(settings["missionList"])

    double = types.SimpleNamespace(
        status=status,
        settings=settings,
        mission_id=None,
        send_to_dcs=send_to_dcs,
        send_to_dcs_sync=sync,
        sync=sync,
        dcs_calls=dcs_calls,
        set_start_calls=set_start_calls,
    )
    double.getMissionList = get_mission_list
    double._mission_write_refused = lambda: ServerImpl._mission_write_refused(double)

    async def set_start_index(index):
        set_start_calls.append(index)
        await ServerImpl.setStartIndex(double, index)

    double.setStartIndex = set_start_index
    double.replaceMission = lambda index, path: ServerImpl.replaceMission(double, index, path)
    return double


# ---------------------------------------------------------------- 1. setStartIndex live vs offline

@pytest.mark.asyncio
@pytest.mark.parametrize("status", DCS_STATES, ids=lambda s: s.name)
async def test_set_start_index_while_a_process_is_up_tells_dcs_and_never_writes_the_file(status):
    double = server(status)
    await ServerImpl.setStartIndex(double, 2)

    assert double.dcs_calls == [{"command": "setStartIndex", "id": 2}]
    assert double.settings.writes == [], "the bot finished in DCS's state, never writing the file"
    assert double.settings.cached == [("listStartIndex", 2)]
    assert await ServerImpl.getStartIndex(double) == 2


# ---------------------------------------------------------------- 2. deleteMission live uses reply

@pytest.mark.asyncio
async def test_delete_mission_live_with_the_matching_dcs_index_skips_set_start_index():
    double = server(Status.RUNNING, start=3, reply_index=2)
    result = await ServerImpl.deleteMission(double, 1)

    assert result == ["B.miz", "C.miz"]
    assert double.set_start_calls == [], "DCS already holds the computed pointer"
    assert double.dcs_calls == [], "no extra setStartIndex command is sent"
    assert double.settings.writes == []
    assert double.settings["missionList"] == ["B.miz", "C.miz"]
    assert double.settings["listStartIndex"] == 2
    assert double.settings["current"] == 2


@pytest.mark.asyncio
async def test_delete_mission_live_with_a_different_dcs_index_moves_the_pointer_once():
    double = server(Status.RUNNING, start=3, reply_index=1)
    result = await ServerImpl.deleteMission(double, 1)

    assert result == ["B.miz", "C.miz"]
    assert double.set_start_calls == [2], "one setStartIndex call with the computed index"
    assert double.dcs_calls == [{"command": "setStartIndex", "id": 2}]
    assert double.settings.writes == [], "still no file write while DCS is up"
    assert double.settings["listStartIndex"] == 2


@pytest.mark.asyncio
async def test_delete_mission_live_without_a_dcs_index_falls_back_to_set_start_index():
    double = server(Status.PAUSED, start=3, reply_index=None)
    await ServerImpl.deleteMission(double, 1)

    assert double.set_start_calls == [2]
    assert double.settings.writes == []


# ---------------------------------------------------------------- 3. addMission live branches

@pytest.mark.asyncio
async def test_add_mission_live_autostart_never_writes_the_file():
    double = server(Status.RUNNING, start=1)
    result = await ServerImpl.addMission(double, "D.miz", autostart=True)

    assert result == ["A.miz", "B.miz", "C.miz", "D.miz"]
    assert double.settings.writes == []
    assert double.settings["missionList"] == ["A.miz", "B.miz", "C.miz", "D.miz"]
    assert double.sync.messages == [{"command": "addMission", "path": "D.miz", "index": -1,
                                     "autostart": True}]


@pytest.mark.asyncio
async def test_add_mission_already_in_list_live_autostart_sets_only_the_cache_pointer():
    double = server(Status.RUNNING, start=2)
    result = await ServerImpl.addMission(double, "A.miz", autostart=True)

    assert result == ["A.miz", "B.miz", "C.miz"]
    assert double.settings.writes == []
    assert double.settings.cached == [("listStartIndex", 1)]
    assert double.settings["listStartIndex"] == 1
    assert double.sync.messages == [] and double.dcs_calls == []


@pytest.mark.asyncio
async def test_add_mission_first_mission_live_sets_the_pointer_in_the_cache_only():
    double = server(Status.STOPPED, missions=(), start=0)
    result = await ServerImpl.addMission(double, "A.miz")

    assert result == ["A.miz"]
    assert double.settings.writes == []
    assert double.settings["missionList"] == ["A.miz"]
    assert double.settings["listStartIndex"] == 1
    assert double.settings.cached == [("missionList", ["A.miz"]), ("listStartIndex", 1)]


# ---------------------------------------------------------------- 4. control: offline writers write

@pytest.mark.asyncio
async def test_offline_writers_keep_writing_the_file():
    setter = server(Status.SHUTDOWN)
    await ServerImpl.setStartIndex(setter, 2)
    assert setter.settings.writes == [("listStartIndex", 2)]

    deleted = server(Status.SHUTDOWN)
    await ServerImpl.deleteMission(deleted, 1)
    assert deleted.settings.writes == [("missionList", ["B.miz", "C.miz"])]

    added = server(Status.SHUTDOWN)
    await ServerImpl.addMission(added, "D.miz")
    assert added.settings.writes == [("missionList", ["A.miz", "B.miz", "C.miz", "D.miz"])]

    replaced = server(Status.SHUTDOWN)
    await ServerImpl.replaceMission(replaced, 1, "D.miz")
    assert replaced.settings.writes == [("missionList", ["D.miz", "B.miz", "C.miz"])]


# ---------------------------------------------------------------- 5. write_file no-op guard

class _Obj:
    def __init__(self, master: bool = True):
        self.log = logging.getLogger("test.mission.write")
        self.node = types.SimpleNamespace(master=master)
        self.name = "test"


def _record_replace(monkeypatch):
    calls = []
    real_replace = os.replace

    def replace(src, dst, *args, **kwargs):
        calls.append((src, dst))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    return calls


def test_write_file_with_identical_bytes_replaces_nothing_and_makes_no_bak(tmp_path, monkeypatch):
    path = tmp_path / "serverSettings.lua"
    settings = SettingsDict(_Obj(), str(path), "cfg")
    settings["name"] = "A"
    before = path.read_bytes()

    calls = _record_replace(monkeypatch)
    settings.write_file()

    assert calls == [], "identical bytes must not reach os.replace"
    assert path.read_bytes() == before
    assert not (tmp_path / "serverSettings.lua.bak").exists()


def test_write_file_with_changed_bytes_writes_and_backs_up(tmp_path, monkeypatch):
    path = tmp_path / "serverSettings.lua"
    settings = SettingsDict(_Obj(), str(path), "cfg")
    settings["name"] = "A"
    before = path.read_bytes()
    dict.__setitem__(settings, "name", "B")

    calls = _record_replace(monkeypatch)
    settings.write_file()

    assert calls, "changed bytes are written through os.replace"
    assert path.read_bytes() != before
    assert (tmp_path / "serverSettings.lua.bak").read_bytes() == before


def test_set_cached_updates_the_cache_without_writing_the_file(tmp_path, monkeypatch):
    path = tmp_path / "serverSettings.lua"
    settings = SettingsDict(_Obj(), str(path), "cfg")
    settings["name"] = "A"
    before = path.read_bytes()

    calls = _record_replace(monkeypatch)
    settings.set_cached("name", "B")

    assert settings["name"] == "B"
    assert calls == [], "the cache setter must not write the file"
    assert path.read_bytes() == before


def test_set_cached_rereads_a_newer_file_before_assigning(tmp_path, monkeypatch):
    path = tmp_path / "serverSettings.lua"
    settings = SettingsDict(_Obj(), str(path), "cfg")
    settings["a"] = 1
    data = dict(settings)
    data["b"] = 2
    path.write_bytes(b"cfg = " + luadata.serialize(data, indent="\t", indent_level=0).encode("utf-8"))
    future = os.path.getmtime(path) + 5
    os.utime(path, (future, future))

    settings.set_cached("c", 3)

    assert settings["b"] == 2, "the newer file was re-read first"
    assert settings["c"] == 3


def test_set_cached_keeps_the_master_rpc(tmp_path):
    settings = SettingsDict(_Obj(master=False), str(tmp_path / "serverSettings.lua"), "cfg")
    calls = []
    settings.update_master = lambda key, value=None, *, method: calls.append((key, value, method))
    settings["name"] = "A"
    calls.clear()

    settings.set_cached("name", "B")

    assert calls == [("name", "B", "set_cached")]


# ---------------------------------------------------------------- 6. RemoteSettingsDict cache RPC

class StubBus:
    """Records the RPCs the remote dict sends to the owning node; no real connection."""

    def __init__(self):
        self.sent: list[tuple[dict, object]] = []
        self.loop = asyncio.get_running_loop()

    async def send_to_node(self, msg, *, node=None):
        self.sent.append((msg, node))


def remote_settings(missions=("A.miz", "B.miz", "C.miz"), start=1):
    """The master-side view of an agent's ``_settings``: a ``RemoteSettingsDict`` on a Server stub."""
    node = types.SimpleNamespace(name="AGENT-1")
    server_stub = types.SimpleNamespace(name="test", node=node)
    settings = RemoteSettingsDict(server_stub, "_settings",
                                  {"missionList": list(missions), "listStartIndex": start})
    bus = StubBus()
    settings.bus = bus
    server_stub._settings = settings
    return server_stub, settings, bus


def servicebus_rpc_resolve(obj, method_name):
    """The ``getattr`` chain ``ServiceBus.rpc`` runs over a dotted ``method`` name."""
    return reduce(lambda attr, part: getattr(attr, part, None), method_name.split("."), obj)


@pytest.mark.asyncio
async def test_remote_set_cached_holds_the_value_and_sends_nothing_back():
    _, settings, bus = remote_settings()

    settings.set_cached("listStartIndex", 2, sync=False)
    await asyncio.sleep(0)

    assert settings["listStartIndex"] == 2
    assert bus.sent == [], "the receiver end must not echo the cache write back"

@pytest.mark.asyncio
async def test_servicebus_rpc_resolves_set_cached_on_the_remote_dict():
    server_stub, settings, bus = remote_settings()
    assert hasattr(RemoteSettingsDict, "set_cached")

    func = servicebus_rpc_resolve(server_stub, "_settings.set_cached")
    assert callable(func), "the RPC target for '_settings.set_cached' must resolve"

    params = inspect.signature(func).parameters
    # the exact params SettingsDict.update_master puts on the wire
    wire = {"key": "listStartIndex", "value": 2, "sync": False}
    assert set(wire) <= set(params), "ServiceBus.rpc rejects params the signature lacks"
    assert params["sync"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["sync"].default is False

    func(**wire)
    await asyncio.sleep(0)

    assert settings["listStartIndex"] == 2
    assert bus.sent == []


@pytest.mark.asyncio
async def test_remote_setitem_still_sends_its_rpc():
    server_stub, settings, bus = remote_settings()

    settings["listStartIndex"] = 2
    await asyncio.sleep(0)

    assert settings["listStartIndex"] == 2
    assert len(bus.sent) == 1
    msg, node = bus.sent[0]
    assert msg == {
        "command": "rpc",
        "object": "Server",
        "server_name": "test",
        "method": "_settings.__setitem__",
        "params": {"key": "listStartIndex", "value": 2}
    }
    assert node is server_stub.node
