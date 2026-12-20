"""Server identity comes from the database when ``serverSettings.lua`` states no usable name.

A damaged or default-named ``serverSettings.lua`` must never rename a server: the ``instances``
row keyed by ``(node, instance)`` is the stable identity, the file is healed back to it, and only a
name the file cleanly STATES can be a rename trigger.

Pinned here:

* a clean parse whose name differs from the stored one is honoured (the webgui rename path), and a
  same-name registration is a no-op;
* literal "DCS Server", a missing name and a regex-fallback parse are all UNSTATED: no rename, the
  stored name wins, the file is healed to it and ``instances.server_name`` is not overwritten;
* an unparseable file is restored from a clean ``.bak`` (the broken one kept as ``.corrupt``), and
  without a valid backup the original error path is unchanged;
* a fresh instance without a file still starts unbound;
* ``InstanceImpl.update_server`` never writes an unstated name over a stored one;
* ``findDCSInstances`` never invents the default name, so an unstated instance is neither a
  duplicate-name group nor a match for the old name on disk.
"""
from __future__ import annotations

import logging
import os
import types

import pytest

from core import Status
from core.data.impl import instanceimpl as instanceimpl_module
from core.data.impl import nodeimpl as nodeimpl_module
from core.data.impl.instanceimpl import InstanceImpl
from core.data.impl.nodeimpl import NodeImpl
from core.data.impl.serverimpl import ServerImpl
from core.utils.helper import SettingsDict
from services.servicebus import service as service_module
from services.servicebus.service import ServiceBus

from core.utils import dcs as dcs_module

NODE = "dcs-a-01"
INSTANCE = "Inst-A"
STORED = "SRS-1"
OTHER = "SRS-2"
DEFAULT = "DCS Server"

GOOD_FILE = f"cfg = {{\n\t[\"name\"] = \"{STORED}\",\n\t[\"port\"] = 10308,\n\t[\"missionList\"] = {{}},\n}}\n"
OTHER_NAME_FILE = f"cfg = {{\n\t[\"name\"] = \"{OTHER}\",\n\t[\"port\"] = 10308,\n\t[\"missionList\"] = {{}},\n}}\n"
DEFAULT_NAME_FILE = f"cfg = {{\n\t[\"name\"] = \"{DEFAULT}\",\n\t[\"port\"] = 10308,\n\t[\"missionList\"] = {{}},\n}}\n"
NO_NAME_FILE = "cfg = {\n\t[\"port\"] = 10308,\n\t[\"missionList\"] = {},\n}\n"
DSMC_FALLBACK_FILE = (
    "-- dsmc style, not loadable as lua by the parser\n"
    f"cfg[\"name\"] = \"{STORED}\"\n"
    "cfg[\"port\"] = 10308\n"
    "cfg[\"missionList\"] = {}\n"
)
BROKEN_FILE = "cfg = {\n\t[\"name\"] = \"SRS-1\",\n\t[\"port\" = 10308,\n}\n"


# -------------------------------------------------------------------------------------- doubles

class _Result:
    def __init__(self, rows):
        self._rows = rows
        self.rowcount = len(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Conn:
    """The slice of a sync psycopg connection the instance identity code uses."""

    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=None):
        statement = " ".join(sql.split())
        params = params or ()
        if statement.startswith("SELECT server_name FROM instances"):
            node, instance = params
            row = self.db.rows.get((node, instance))
            value = row["server_name"] if row else None
            return _Result([(value,)] if value is not None else [])
        if statement.startswith("INSERT INTO instances"):
            node, instance, port = params
            row = self.db.rows.setdefault((node, instance), {"server_name": None})
            row["port"] = port
            return _Result([])
        if statement.startswith("UPDATE instances SET server_name ="):
            name, node, instance = params
            row = self.db.rows.setdefault((node, instance), {"port": None})
            row["server_name"] = name
            self.db.updates.append((statement, params))
            return _Result([])
        if statement.startswith("UPDATE instances SET last_seen"):
            node, instance = params
            self.db.rows.setdefault((node, instance), {"port": None})
            self.db.updates.append((statement, params))
            return _Result([])
        raise AssertionError(f"unmodelled statement: {statement}")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Pool:
    def __init__(self, rows=None):
        self.rows = dict(rows or {})
        self.updates = []

    def connection(self):
        return _Conn(self)


class _Node:
    def __init__(self, pool, *, master=True):
        self.name = NODE
        self.pool = pool
        self.apool = pool
        self.config = types.SimpleNamespace()
        self.locals = {}
        self.master = master


class _Autoexec:
    def __init__(self, instance=None):
        self.instance = instance
        self.webgui_port = 8088
        self.net = {}
        self.crash_report_mode = None


def _write_settings(home, text):
    path = os.path.join(home, "Config", "serverSettings.lua")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as outfile:
        outfile.write(text)
    return path


def _read_name(path):
    import luadata
    return luadata.read(path, encoding="utf-8").get("name")


def _make_instance(tmp_path, monkeypatch, *, file_text=None, stored=None, name=INSTANCE):
    monkeypatch.setattr(instanceimpl_module, "Autoexec", _Autoexec)
    home = tmp_path / name
    os.makedirs(home / "Config", exist_ok=True)
    if file_text is not None:
        _write_settings(str(home), file_text)
    rows = {(NODE, name): {"port": 6666, "server_name": stored}} if stored is not None else {}
    pool = _Pool(rows)
    node = _Node(pool)
    instance = InstanceImpl(name=name, node=node,
                            locals={"home": str(home), "bot_port": 6666, "dcs_port": 10308,
                                    "webgui_port": 8088})
    return instance, pool, home


class _FakeSettings(dict):
    def __init__(self, *args, used_fallback_parser=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.used_fallback_parser = used_fallback_parser


class _ServerShape:
    """The slice of a ``ServerImpl`` the registration check and rename path read."""

    def __init__(self, name, settings, *, status=Status.SHUTDOWN, is_remote=False):
        self.name = name
        self.settings = settings
        self.status = status
        self.is_remote = is_remote
        self.process = object()
        self.renamed = []

    async def rename(self, new_name, update_settings=False):
        self.renamed.append((new_name, update_settings))


class _AsyncResult:
    def __init__(self, rows):
        self._rows = rows
        self.rowcount = len(rows)

    async def fetchone(self):
        return self._rows[0] if self._rows else None


class _AsyncConn:
    def __init__(self, rows):
        self._rows = rows

    async def execute(self, sql, params=None):
        assert "SELECT server_name" in " ".join(sql.split())
        return _AsyncResult(self._rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _AsyncPool:
    def __init__(self, stored_name):
        self._rows = [(stored_name,)] if stored_name else []

    def connection(self):
        return _AsyncConn(self._rows)


def _make_bus(servers, stored_name):
    bus = object.__new__(ServiceBus)
    bus.version = "1.0.0"
    bus.node = types.SimpleNamespace(name=NODE, master=True)
    bus.log = logging.getLogger("tests.server_identity.bus")
    bus.servers = dict(servers)
    bus.apool = _AsyncPool(stored_name)
    bus.udp_server = types.SimpleNamespace(message_queue={},
                                           process_messages=lambda name: None)
    bus.intercom_channel = None
    bus.broadcasts_channel = None
    return bus


async def _register(bus, server_name, port=6666):
    return await bus.register_server({
        "server_name": server_name,
        "hook_version": bus.version,
        "port": port,
    })


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 1. stated names are honoured; a same name is not a rename


def test_a_stated_different_name_is_honoured_and_the_db_row_is_updated(tmp_path, monkeypatch):
    instance, pool, home = _make_instance(tmp_path, monkeypatch, file_text=OTHER_NAME_FILE,
                                          stored=STORED)

    assert instance.server_name == OTHER, "the stated name wins over the stored one"
    assert _read_name(os.path.join(str(home), "Config", "serverSettings.lua")) == OTHER
    instance.update_server(types.SimpleNamespace(name=instance.server_name))
    assert pool.rows[(NODE, INSTANCE)]["server_name"] == OTHER, "a stated name may update the row"


def test_a_stated_same_name_changes_nothing(tmp_path, monkeypatch):
    instance, pool, home = _make_instance(tmp_path, monkeypatch, file_text=GOOD_FILE,
                                          stored=STORED)
    path = os.path.join(str(home), "Config", "serverSettings.lua")
    before = open(path, "rb").read()

    assert instance.server_name == STORED
    assert open(path, "rb").read() == before, "nothing to heal when the stated name matches"
    assert pool.rows[(NODE, INSTANCE)]["server_name"] == STORED


@pytest.mark.asyncio
async def test_registration_auto_renames_only_a_stated_different_name(monkeypatch):
    monkeypatch.setattr(service_module.utils, "findDCSInstances",
                        lambda name=None: {INSTANCE: name} if name == STORED else {})
    server = _ServerShape(OTHER, _FakeSettings({"name": OTHER}))
    bus = _make_bus({OTHER: server}, STORED)

    assert await _register(bus, OTHER) is True

    assert server.renamed == [(OTHER, False)], "the stated rename path still runs"


@pytest.mark.asyncio
async def test_registration_keeps_a_same_name_without_renaming():
    server = _ServerShape(STORED, _FakeSettings({"name": STORED}))
    bus = _make_bus({STORED: server}, STORED)

    assert await _register(bus, STORED) is True

    assert server.renamed == [], "a same-name registration is not a rename"


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 2. unstated names never rename: the stored name wins and the file is healed


@pytest.mark.parametrize("file_text", [DEFAULT_NAME_FILE, NO_NAME_FILE, DSMC_FALLBACK_FILE],
                         ids=["default-literal", "missing-name", "regex-fallback"])
def test_unstated_name_uses_the_stored_identity_and_heals_the_file(tmp_path, monkeypatch, file_text):
    instance, pool, home = _make_instance(tmp_path, monkeypatch, file_text=file_text,
                                          stored=STORED)
    path = os.path.join(str(home), "Config", "serverSettings.lua")

    assert instance.server_name == STORED, "the instances row's server_name wins"
    assert _read_name(path) == STORED, "the file was healed to the stored name"
    assert pool.rows[(NODE, INSTANCE)]["server_name"] == STORED, "the stored row is untouched"
    if file_text == DSMC_FALLBACK_FILE:
        import luadata
        assert luadata.read(path, encoding="utf-8")["name"] == STORED, "healed to a clean lua file"


@pytest.mark.asyncio
@pytest.mark.parametrize("reported, settings", [
    (DEFAULT, _FakeSettings({"name": DEFAULT})),
    (OTHER, _FakeSettings({"name": OTHER}, used_fallback_parser=True)),
    (DEFAULT, _FakeSettings({})),
], ids=["default-literal", "regex-fallback", "missing-name"])
async def test_registration_never_renames_an_unstated_name(monkeypatch, reported, settings):
    monkeypatch.setattr(service_module.utils, "findDCSInstances", lambda name=None: {})
    server = _ServerShape(reported, settings)
    bus = _make_bus({reported: server}, STORED)

    assert await _register(bus, reported) is True

    assert server.renamed == [], "an unstated name is never a rename trigger"
    assert server.name == STORED and bus.servers.get(STORED) is server
    assert reported not in bus.servers


@pytest.mark.asyncio
async def test_registration_aborts_an_unstated_name_when_the_stored_name_is_live():
    server = _ServerShape(DEFAULT, _FakeSettings({"name": DEFAULT}))
    live = _ServerShape(STORED, _FakeSettings({"name": STORED}))
    bus = _make_bus({DEFAULT: server, STORED: live}, STORED)

    assert await _register(bus, DEFAULT) is False

    assert server.renamed == []
    assert bus.servers == {STORED: live}, "the unstated entry is dropped, the live one kept"


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 3. a broken file is restored from a clean .bak, or fails as before


def test_a_broken_file_is_restored_from_a_valid_bak(tmp_path, caplog):
    path = tmp_path / "serverSettings.lua"
    path.write_text(BROKEN_FILE, encoding="utf-8")
    (tmp_path / "serverSettings.lua.bak").write_text(GOOD_FILE, encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        settings = SettingsDict(types.SimpleNamespace(log=logging.getLogger("test.identity")),
                                str(path), "cfg")

    assert dict(settings)["name"] == STORED, "the backup's content was restored"
    assert path.read_text(encoding="utf-8") == GOOD_FILE
    corrupt = tmp_path / "serverSettings.lua.corrupt"
    assert corrupt.exists() and corrupt.read_text(encoding="utf-8") == BROKEN_FILE, \
        "the broken file is kept aside"
    assert settings.used_fallback_parser is False
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "serverSettings.lua", "serverSettings.lua.bak", "serverSettings.lua.corrupt"]
    assert "restored from" in caplog.text


def test_a_broken_file_without_a_valid_bak_still_raises(tmp_path):
    path = tmp_path / "serverSettings.lua"
    path.write_text(BROKEN_FILE, encoding="utf-8")

    with pytest.raises(Exception):
        SettingsDict(types.SimpleNamespace(log=logging.getLogger("test.identity")),
                     str(path), "cfg")

    assert path.read_text(encoding="utf-8") == BROKEN_FILE
    assert not (tmp_path / "serverSettings.lua.corrupt").exists()


def test_a_broken_file_with_a_broken_bak_still_raises(tmp_path):
    path = tmp_path / "serverSettings.lua"
    path.write_text(BROKEN_FILE, encoding="utf-8")
    (tmp_path / "serverSettings.lua.bak").write_text(BROKEN_FILE, encoding="utf-8")

    with pytest.raises(Exception):
        SettingsDict(types.SimpleNamespace(log=logging.getLogger("test.identity")),
                     str(path), "cfg")

    assert path.read_text(encoding="utf-8") == BROKEN_FILE
    assert not (tmp_path / "serverSettings.lua.corrupt").exists()


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 4. a fresh instance (no file, no DB row) stays unbound as before


def test_a_fresh_instance_without_a_file_stays_unbound(tmp_path, monkeypatch):
    instance, pool, home = _make_instance(tmp_path, monkeypatch, file_text=None, stored=None)

    assert instance.server_name is None
    assert not os.path.exists(os.path.join(str(home), "Config", "serverSettings.lua"))
    assert pool.rows[(NODE, INSTANCE)]["server_name"] is None
    assert pool.rows[(NODE, INSTANCE)]["port"] == 6666


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 5. update_server never overwrites a stored name with an unstated/default one


@pytest.mark.parametrize("bad_name", [DEFAULT, "", "   "])
def test_update_server_leaves_a_stored_name_alone_for_an_unstated_name(tmp_path, monkeypatch,
                                                                      bad_name):
    instance, pool, _ = _make_instance(tmp_path, monkeypatch, file_text=GOOD_FILE,
                                       stored=STORED)

    instance.update_server(types.SimpleNamespace(name=bad_name))

    assert pool.rows[(NODE, INSTANCE)]["server_name"] == STORED
    assert all("SET server_name" not in statement for statement, _ in pool.updates)


def test_update_server_still_writes_a_stated_name(tmp_path, monkeypatch):
    instance, pool, _ = _make_instance(tmp_path, monkeypatch, file_text=GOOD_FILE,
                                       stored=STORED)

    instance.update_server(types.SimpleNamespace(name=OTHER))

    assert pool.rows[(NODE, INSTANCE)]["server_name"] == OTHER


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# the default name is never invented


class _PlainObj:
    def __init__(self, log):
        self.log = log
        self.node = types.SimpleNamespace(master=True)


@pytest.mark.parametrize("file_text, expected", [
    (GOOD_FILE, STORED),
    (DEFAULT_NAME_FILE, DEFAULT),
    (NO_NAME_FILE, None),
])
def test_prepare_heals_only_an_unstated_name(tmp_path, monkeypatch, file_text, expected):
    """_prepare never uses 'DCS Server' as a fallback: an unstated name is healed to self.name,
    a stated one is left as the file states it."""
    path = tmp_path / "serverSettings.lua"
    path.write_text(file_text, encoding="utf-8")
    server = object.__new__(ServerImpl)
    server.name = STORED
    server.locals = {}
    server.log = logging.getLogger("test.identity.prepare")
    server._settings = SettingsDict(_PlainObj(server.log), str(path), "cfg")
    server._install_luas = lambda: None

    server._prepare()

    got = _read_name(str(path))
    if expected == DEFAULT:
        assert got == STORED, "the default literal is healed to the resolved name"
    elif expected is None:
        assert got == STORED, "a missing name is healed to the resolved name"
    else:
        assert got == STORED, "a matching stated name is kept"


def test_prepare_leaves_a_stated_different_name_alone(tmp_path):
    path = tmp_path / "serverSettings.lua"
    path.write_text(OTHER_NAME_FILE, encoding="utf-8")
    server = object.__new__(ServerImpl)
    server.name = STORED
    server.locals = {}
    server.log = logging.getLogger("test.identity.prepare")
    server._settings = SettingsDict(_PlainObj(server.log), str(path), "cfg")
    server._install_luas = lambda: None

    server._prepare()

    assert _read_name(str(path)) == OTHER, "a stated name is honoured, never overwritten"


def test_find_dcs_instances_never_invents_the_default_name(tmp_path, monkeypatch):
    saved_games = tmp_path / "Saved Games"
    for folder, text in {
        "good": GOOD_FILE,
        "default": DEFAULT_NAME_FILE,
        "missing": NO_NAME_FILE,
        "fallback": DSMC_FALLBACK_FILE,
    }.items():
        (saved_games / folder / "Config").mkdir(parents=True)
        (saved_games / folder / "Config" / "serverSettings.lua").write_text(text,
                                                                            encoding="utf-8")
    monkeypatch.setattr(dcs_module, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(dcs_module, "SAVED_GAMES", str(saved_games))

    found = dcs_module.findDCSInstances()

    assert found == {"good": STORED, "default": "n/a", "missing": "n/a", "fallback": "n/a"}
    assert "n/a" != DEFAULT, "the default literal is never returned as a name"
    assert dcs_module.findDCSInstances(DEFAULT) == {}, \
        "an unstated instance is never a match for the old default name"
    assert dcs_module.findDCSInstances(STORED) == {"good": STORED}


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 6. node boot: the instances row's server_name survives init_instances so the heal works at boot

REAL_NAME = "Real Name"
CLEAN_STATED = "Clean Stated"
GONE = "Inst-Gone"
CLEAN = "Inst-Clean"


class _BootResult:
    def __init__(self, rows):
        self._rows = rows
        self.rowcount = len(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _BootSyncConn:
    """The slice of the sync pool ``InstanceImpl`` uses during boot (read identity, upsert port)."""

    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=None):
        statement = " ".join(sql.split())
        params = params or ()
        if statement.startswith("SELECT server_name FROM instances"):
            node, instance = params
            row = self.db.rows.get((node, instance))
            value = row["server_name"] if row else None
            return _BootResult([(value,)] if value is not None else [])
        if statement.startswith("INSERT INTO instances"):
            node, instance, port = params
            row = self.db.rows.setdefault((node, instance), {"server_name": None})
            row["port"] = port
            return _BootResult([])
        if statement.startswith("UPDATE instances SET server_name ="):
            name, node, instance = params
            row = self.db.rows.setdefault((node, instance), {"port": None})
            row["server_name"] = name
            self.db.updates.append((statement, params))
            return _BootResult([])
        if statement.startswith("UPDATE instances SET last_seen"):
            self.db.updates.append((statement, params))
            return _BootResult([])
        raise AssertionError(f"unmodelled sync statement: {statement}")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _BootAsyncConn:
    """The slice of the async ``apool`` ``init_instances`` uses: the boot DELETE of stale rows."""

    def __init__(self, db):
        self.db = db

    async def execute(self, sql, params=None):
        statement = " ".join(sql.split())
        if statement.startswith("DELETE FROM instances WHERE node = %s") and \
                "instance <> ALL(%s)" in statement:
            node, keep = params
            for key in [key for key in self.db.rows if key[0] == node and key[1] not in keep]:
                del self.db.rows[key]
            return _BootResult([])
        if statement == "DELETE FROM instances WHERE node = %s":
            (node,) = params
            for key in [key for key in self.db.rows if key[0] == node]:
                del self.db.rows[key]
            return _BootResult([])
        raise AssertionError(f"unmodelled async statement: {statement}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _BootDB:
    """A shared ``instances`` table for the sync pool and the async apool of a booting node."""

    def __init__(self, rows=None):
        self.rows = {key: dict(value) for key, value in (rows or {}).items()}
        self.updates = []


class _BootPool:
    def __init__(self, db):
        self.db = db

    def connection(self):
        return _BootSyncConn(self.db)


class _BootAPool:
    def __init__(self, db):
        self.db = db

    def connection(self):
        return _BootAsyncConn(self.db)


def _boot_node(db, config_dir):
    """A real ``NodeImpl`` in its local shape; the pool doubles share one ``instances`` table."""
    node = object.__new__(NodeImpl)
    node.name = NODE
    node.pool = _BootPool(db)
    node.apool = _BootAPool(db)
    node.config = types.SimpleNamespace()
    node.config_dir = str(config_dir)
    node.locals = {}
    node.instances = {}
    node.log = logging.getLogger("tests.server_identity.boot")
    node._master = True
    return node


class _ConstructFactory:
    """``DataObjectFactory`` double: builds the real class from the passed kwargs."""

    def new(self, cls, **kwargs):
        return cls(**kwargs)


@pytest.mark.asyncio
async def test_boot_keeps_the_stored_server_name_and_heals_the_damaged_file(tmp_path, monkeypatch):
    monkeypatch.setattr(instanceimpl_module, "Autoexec", _Autoexec)
    monkeypatch.setattr(nodeimpl_module, "DataObjectFactory", lambda: _ConstructFactory())
    monkeypatch.setattr(nodeimpl_module.utils, "findDCSInstances", lambda *a, **k: {})

    home_a = tmp_path / INSTANCE
    _write_settings(str(home_a), DEFAULT_NAME_FILE)
    home_clean = tmp_path / CLEAN
    _write_settings(str(home_clean), f"cfg = {{\n\t[\"name\"] = \"{CLEAN_STATED}\",\n"
                                     f"\t[\"port\"] = 10308,\n\t[\"missionList\"] = {{}},\n}}\n")

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "nodes.yaml").write_text(
        f"{NODE}:\n"
        f"  listen_address: 127.0.0.1\n"
        f"  listen_port: 10042\n"
        f"  instances:\n"
        f"    {INSTANCE}:\n"
        f"      home: {home_a}\n"
        f"      bot_port: 6666\n"
        f"    {CLEAN}:\n"
        f"      home: {home_clean}\n"
        f"      bot_port: 6667\n",
        encoding="utf-8")

    db = _BootDB({
        (NODE, INSTANCE): {"server_name": REAL_NAME, "port": 12345},
        (NODE, GONE): {"server_name": "Gone Name", "port": 6669},
        (NODE, CLEAN): {"server_name": "Old Clean", "port": 6667},
    })
    node = _boot_node(db, config_dir)
    node.locals = {"instances": {
        INSTANCE: {"home": str(home_a), "bot_port": 6666},
        CLEAN: {"home": str(home_clean), "bot_port": 6667},
    }}

    await node.init_instances()

    assert db.rows[(NODE, INSTANCE)]["server_name"] == REAL_NAME, \
        "the stored server_name must survive the boot"
    assert db.rows[(NODE, INSTANCE)]["port"] == 6666, "port stamping still updates the row"
    instance = node.instances[INSTANCE]
    assert instance.server_name == REAL_NAME, "the boot heal resolves the stored name"
    assert _read_name(os.path.join(str(home_a), "Config", "serverSettings.lua")) == REAL_NAME, \
        "the damaged file is healed to the stored name at boot"
    assert (NODE, GONE) not in db.rows, "a stale instance row is deleted"
    clean = node.instances[CLEAN]
    assert clean.server_name == CLEAN_STATED, "a clean stated name is still taken from the file"
    assert _read_name(os.path.join(str(home_clean), "Config", "serverSettings.lua")) == CLEAN_STATED, \
        "a clean stated file is left untouched"
    names = [row["server_name"] for row in db.rows.values() if row.get("server_name")]
    assert len(names) == len(set(names)), "the unique server_name index is not violated"
