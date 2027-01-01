"""``database.lock_timeout``: a blocked statement on a node pool fails loudly instead of waiting forever.

``NodeImpl.init_db`` builds three pools (SyncPool, AsyncPool, ClusterPool). Each one carries a
psycopg ``options='-c lock_timeout=<ms>'`` connection kwarg so a statement that waits for a row lock
is cancelled by PostgreSQL (``LockNotAvailable``) instead of hanging the boot behind an
idle-in-transaction backend. The sticky heartbeat connections deliberately do NOT carry it: they
wait on ``pg_advisory_lock``, which ``lock_timeout`` would abort.

These pins read the value the bot itself would hand the pool (a stand-in pool factory recording the
constructor kwargs, the harness ``tests/test_db_pool_timeout_ladder.py`` uses) and hold the schema
declaration to the code's constants.
"""
from __future__ import annotations

import asyncio
import inspect
import types
from pathlib import Path

import pytest

from core.data.impl import nodeimpl

REPO_ROOT = Path(__file__).resolve().parent.parent
NODES_SCHEMA = REPO_ROOT / "schemas" / "nodes_schema.yaml"
MAIN_SCHEMA = REPO_ROOT / "schemas" / "main_schema.yaml"
NODES_SAMPLE = REPO_ROOT / "samples" / "nodes.yaml"
MAIN_SAMPLE = REPO_ROOT / "samples" / "main.yaml"

SCHEMA_FILES = ([str(NODES_SCHEMA)]
                + sorted(str(path) for path in (REPO_ROOT / "extensions").rglob("*_schema.yaml")))

HEAD = "Legion:\n  listen_address: 127.0.0.1\n  listen_port: 10042\n"
DATABASE_HEAD = HEAD + ("  database:\n"
                        "    url: postgresql://dcssb:***@localhost:5432/dcssb\n")

MASTER_URL = "postgresql://dcssb:***@localhost:5432/dcssb"
CLUSTER_URL = "postgresql://dcssb:***@localhost:5432/dcssb_nodes"


# --------------------------------------------------------------------- the clamp helper

def test_the_lock_wait_is_30_seconds_by_default():
    assert nodeimpl.lock_timeout({}) == nodeimpl.LOCK_TIMEOUT_DEFAULT == 30.0
    assert nodeimpl.lock_timeout(None) == 30.0
    assert nodeimpl.lock_timeout_options({}) == {"options": "-c lock_timeout=30000"}


def test_a_configured_lock_wait_is_honoured():
    assert nodeimpl.lock_timeout({"lock_timeout": 12.5}) == 12.5
    assert nodeimpl.lock_timeout_options({"lock_timeout": 12.5}) == {"options": "-c lock_timeout=12500"}


def test_zero_disables_the_lock_wait_and_sends_no_guc():
    assert nodeimpl.lock_timeout({"lock_timeout": 0}) == 0.0
    assert nodeimpl.lock_timeout({"lock_timeout": 0.0}) == 0.0
    assert nodeimpl.lock_timeout_options({"lock_timeout": 0}) == {}


@pytest.mark.parametrize("configured", [0.5, 1, 4.9, -5])
def test_the_floor_lifts_a_configured_value_below_the_range(configured):
    """A value between 0 and 5 (or negative) waits at least 5 s — only exact 0 disables."""
    assert nodeimpl.lock_timeout({"lock_timeout": configured}) == nodeimpl.LOCK_TIMEOUT_MIN == 5.0
    assert nodeimpl.lock_timeout_options({"lock_timeout": configured}) == {"options": "-c lock_timeout=5000"}


@pytest.mark.parametrize("configured", [300.5, 600, 10_000])
def test_the_ceiling_caps_a_configured_value(configured):
    assert nodeimpl.lock_timeout({"lock_timeout": configured}) == nodeimpl.LOCK_TIMEOUT_MAX == 300.0
    assert nodeimpl.lock_timeout_options({"lock_timeout": configured}) == {"options": "-c lock_timeout=300000"}


@pytest.mark.parametrize("configured", ["soon", None, "", [20], float("nan")])
def test_a_lock_wait_that_is_not_a_number_falls_back_to_the_default(configured):
    assert nodeimpl.lock_timeout({"lock_timeout": configured}) == nodeimpl.LOCK_TIMEOUT_DEFAULT


def test_the_constant_ladder_is_ordered():
    assert nodeimpl.LOCK_TIMEOUT_DISABLED == 0.0
    assert nodeimpl.LOCK_TIMEOUT_DISABLED < nodeimpl.LOCK_TIMEOUT_MIN < nodeimpl.LOCK_TIMEOUT_DEFAULT
    assert nodeimpl.LOCK_TIMEOUT_DEFAULT < nodeimpl.LOCK_TIMEOUT_MAX


def test_psycopg_accepts_the_options_kwarg_the_pools_receive():
    """``options`` is a libpq connection parameter; the pool hands the kwargs straight to psycopg."""
    from psycopg.conninfo import make_conninfo

    conninfo = make_conninfo(MASTER_URL, **nodeimpl.lock_timeout_options({}))
    assert "options='-c lock_timeout=30000'" in conninfo


# --------------------------------------------------------------------- wired into the three pools

class _SyncPool:
    """Records the kwargs of every sync pool the node builds, keyed by pool name."""

    seen: dict[str, dict] = {}

    @staticmethod
    def check_connection(conn) -> bool:
        return True

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        _SyncPool.seen[kwargs["name"]] = kwargs

    def open(self) -> None:
        return None


class _AsyncPool:
    """Records the kwargs of every async pool the node builds, keyed by pool name."""

    seen: dict[str, dict] = {}

    @staticmethod
    def check_connection(conn) -> bool:
        return True

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        _AsyncPool.seen[kwargs["name"]] = kwargs

    async def open(self) -> None:
        return None


class _Cursor:
    async def fetchone(self):
        return ("16.2",)


class _Connection:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def execute(self, *args, **kwargs):
        return _Cursor()


async def _connect(url, **kwargs):
    return _Connection()


async def _no_check(*args, **kwargs):
    return None


def _quiet_log():
    return types.SimpleNamespace(**{level: (lambda *a, **k: None)
                                    for level in ("debug", "info", "warning", "error", "exception")})


def _build_pools(monkeypatch, locals_: dict, config: dict | None = None) -> dict[str, dict]:
    """Run ``NodeImpl.init_db`` with *locals_* and answer the pools' constructor kwargs."""
    _AsyncPool.seen = {}
    _SyncPool.seen = {}
    monkeypatch.setattr(nodeimpl.psycopg.AsyncConnection, "connect", _connect)
    monkeypatch.setattr(nodeimpl, "ConnectionPool", _SyncPool)
    monkeypatch.setattr(nodeimpl, "AsyncConnectionPool", _AsyncPool)
    nodeimpl._sync_pools.clear()
    node = types.SimpleNamespace(
        name="Legion",
        locals=locals_,
        config=config or {"database": {"url": CLUSTER_URL}},
        log=_quiet_log(),
        get_database_urls=lambda: (CLUSTER_URL, MASTER_URL),
        _check_postgres_version=_no_check,
    )
    asyncio.run(nodeimpl.NodeImpl.init_db(node))
    nodeimpl._sync_pools.clear()
    return {**_SyncPool.seen, **_AsyncPool.seen}


POOL_NAMES = ("SyncPool", "AsyncPool", "ClusterPool")


def test_all_three_pools_carry_the_default_lock_timeout(monkeypatch):
    pools = _build_pools(monkeypatch, {"database": {"url": MASTER_URL}})
    assert set(pools) == set(POOL_NAMES), "the harness is federated, so all three pools are built"
    for name in POOL_NAMES:
        assert pools[name]["kwargs"].get("options") == "-c lock_timeout=30000", \
            f"{name} does not carry the default lock_timeout GUC: {pools[name]['kwargs']}"


def test_a_configured_lock_timeout_reaches_all_three_pools(monkeypatch):
    pools = _build_pools(monkeypatch, {"database": {"url": MASTER_URL, "lock_timeout": 12.5}})
    for name in POOL_NAMES:
        assert pools[name]["kwargs"].get("options") == "-c lock_timeout=12500", \
            f"{name} did not receive the configured lock_timeout: {pools[name]['kwargs']}"


def test_a_clamped_lock_timeout_reaches_the_pools(monkeypatch):
    pools = _build_pools(monkeypatch, {"database": {"url": MASTER_URL, "lock_timeout": 1000}})
    for name in POOL_NAMES:
        assert pools[name]["kwargs"].get("options") == "-c lock_timeout=300000"


def test_zero_sends_no_options_kwarg_at_all(monkeypatch):
    pools = _build_pools(monkeypatch, {"database": {"url": MASTER_URL, "lock_timeout": 0}})
    for name in POOL_NAMES:
        assert "options" not in pools[name]["kwargs"], \
            f"{name} still carries an options kwarg with lock_timeout disabled: {pools[name]['kwargs']}"


def test_the_main_yaml_database_block_is_the_fallback(monkeypatch):
    """A node without a database block of its own reads main.yaml's, lock_timeout included."""
    pools = _build_pools(monkeypatch, {}, config={"database": {"url": CLUSTER_URL, "lock_timeout": 15}})
    for name in POOL_NAMES:
        assert pools[name]["kwargs"].get("options") == "-c lock_timeout=15000", \
            f"{name} ignored main.yaml's lock_timeout: {pools[name]['kwargs']}"


def test_the_nodes_own_database_block_wins_over_main_yaml(monkeypatch):
    pools = _build_pools(monkeypatch, {"database": {"url": MASTER_URL, "lock_timeout": 9}},
                         config={"database": {"url": CLUSTER_URL, "lock_timeout": 15}})
    for name in POOL_NAMES:
        assert pools[name]["kwargs"].get("options") == "-c lock_timeout=9000"


# --------------------------------------------------------------------- the heartbeat exclusion

class _RaisingConnection:
    """Aborts ``heartbeat()`` right after the sticky connection was built."""

    async def execute(self, *args, **kwargs):
        raise RuntimeError("stop here")


def _heartbeat_connect_kwargs(monkeypatch, locals_: dict) -> dict:
    """Run ``heartbeat()`` until its first statement and answer the sticky connect's kwargs."""
    captured: dict = {}

    async def connect(conninfo, **kwargs):
        captured.update(kwargs)
        captured["_conninfo"] = conninfo
        return _RaisingConnection()

    monkeypatch.setattr(nodeimpl.psycopg.AsyncConnection, "connect", connect)
    shutdown = asyncio.Event()
    node = types.SimpleNamespace(
        guild_id=112233445566,
        name="Legion",
        locals=locals_,
        log=_quiet_log(),
        _heartbeat_conn=None,
        _master=False,
        _ready=False,
        _heartbeat_write_error=False,
        unregister_grace=120,
        cpool=types.SimpleNamespace(conninfo=CLUSTER_URL, closed=False),
        node=types.SimpleNamespace(is_shutdown=shutdown),
    )
    with pytest.raises(RuntimeError):
        asyncio.run(nodeimpl.NodeImpl.heartbeat(node))
    return captured


def test_the_heartbeat_connection_carries_no_lock_timeout(monkeypatch):
    """The sticky connection waits on pg_advisory_lock, so lock_timeout must not reach it."""
    kwargs = _heartbeat_connect_kwargs(monkeypatch, {"database": {"url": MASTER_URL, "lock_timeout": 12}})
    assert kwargs["_conninfo"] == CLUSTER_URL, "the harness did not reach the sticky connection"
    assert kwargs.get("application_name") == "DCSSB:Legion"
    assert "options" not in kwargs, f"the heartbeat connection carries a lock_timeout GUC: {kwargs}"


def test_the_heartbeat_connection_says_why_it_is_excluded():
    """The exclusion has to be stated where the sticky connection is built."""
    source = inspect.getsource(nodeimpl.NodeImpl.heartbeat)
    index = source.index("_heartbeat_conn = await psycopg.AsyncConnection.connect")
    nearby = source[max(0, index - 600):index]
    assert "lock_timeout" in nearby and "pg_advisory_lock" in nearby, \
        "the heartbeat connect site does not explain the lock_timeout exclusion"


# --------------------------------------------------------------------- schema / docs

def _database_mapping(schema: Path) -> dict:
    from ruamel.yaml import YAML

    document = YAML(typ="safe").load(schema.read_text(encoding="utf-8"))
    if schema == NODES_SCHEMA:
        return document["mapping"]["regex;(.+)"]["mapping"]["database"]["mapping"]
    return document["mapping"]["database"]["mapping"]


def _validate_nodes(text: str, tmp_path: Path):
    """Validate *text* against the real node schema, ``func:`` helpers stubbed; returns the data."""
    from pykwalify.core import Core

    extension = tmp_path / "ext.py"
    extension.write_text(
        "def unique_port(value, rule_obj, path):\n    return True\n"
        "def dir_exists(value, rule_obj, path):\n    return True\n"
        "def is_node(value, rule_obj, path):\n    return True\n"
        "def str_or_list(value, rule_obj, path):\n    return True\n"
        "def text_or_list(value, rule_obj, path):\n    return True\n",
        encoding="utf-8")
    source = tmp_path / "nodes.yaml"
    source.write_text(text, encoding="utf-8")
    return Core(source_file=str(source), schema_files=SCHEMA_FILES,
                extensions=[str(extension)]).validate()


@pytest.mark.parametrize(("schema", "label"), [(NODES_SCHEMA, "nodes"), (MAIN_SCHEMA, "main")])
def test_the_schema_declares_lock_timeout_in_the_database_block(schema, label):
    block = _database_mapping(schema)
    assert "lock_timeout" in block, f"{label}_schema does not declare lock_timeout in database"
    rule = block["lock_timeout"]
    assert rule["type"] == "float"
    assert rule["nullable"] is False
    assert rule["default"] == nodeimpl.LOCK_TIMEOUT_DEFAULT
    assert rule["range"] == {"min": 0.0, "max": nodeimpl.LOCK_TIMEOUT_MAX}
    assert float(rule["example"]) == nodeimpl.LOCK_TIMEOUT_DEFAULT
    desc = str(rule["desc"])
    assert "LockNotAvailable" in desc, "the description has to name the error the operator sees"
    assert "pg_advisory_lock" in desc, "the description has to name the untouched connections"


def test_a_node_declaring_lock_timeout_validates(tmp_path):
    _validate_nodes(DATABASE_HEAD + "    lock_timeout: 12.5\n", tmp_path)


@pytest.mark.parametrize("value", ["0", "5.0", "30", "300.0"])
def test_the_boundaries_and_the_disable_value_are_accepted(value, tmp_path):
    _validate_nodes(DATABASE_HEAD + f"    lock_timeout: {value}\n", tmp_path)


@pytest.mark.parametrize(("value", "why"), [
    ("-1", "less than min limit"),
    ("300.1", "greater than max limit"),
    ('"x"', "not of type 'float'"),
])
def test_the_schema_refuses_a_value_the_code_would_not_use(value, why, tmp_path):
    from pykwalify.errors import SchemaError

    with pytest.raises(SchemaError) as raised:
        _validate_nodes(DATABASE_HEAD + f"    lock_timeout: {value}\n", tmp_path)
    assert "lock_timeout" in str(raised.value)
    assert why in str(raised.value), f"{value} was refused for another reason: {raised.value}"


def test_the_schema_applies_the_default_when_the_key_is_unset(tmp_path):
    data = _validate_nodes(DATABASE_HEAD, tmp_path)
    assert data["Legion"]["database"]["lock_timeout"] == nodeimpl.LOCK_TIMEOUT_DEFAULT == 30.0


def test_the_shipped_samples_document_the_key():
    nodes_text = NODES_SAMPLE.read_text(encoding="utf-8")
    main_text = MAIN_SAMPLE.read_text(encoding="utf-8")
    assert any(line.lstrip().startswith("# lock_timeout:") for line in nodes_text.splitlines()), \
        "samples/nodes.yaml no longer documents lock_timeout"
    assert any(line.lstrip().startswith("# lock_timeout:") for line in main_text.splitlines()), \
        "samples/main.yaml no longer documents lock_timeout"
