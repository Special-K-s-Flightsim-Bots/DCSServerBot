"""The async pool's runtime tuning keys: declared in ``nodes.yaml``, wired into the pool.

``core/data/impl/nodeimpl.py`` builds the pool from the node's ``database`` block, the same block
the installer already writes (``url``, ``pool_min``, ``pool_max``). Three keys are declared next to
those: ``max_waiting`` (read today but never declared, so a typo silently did nothing),
``num_workers`` (today hardcoded as ``pool_max // 2``) and ``executor_threads`` (today the
interpreter's ``min(32, cpu_count + 4)`` and nobody can size it).

These pins run the real pool-building block against stand-in pool factories — the harness the
timeout-ladder pins already use — so they read the numbers the bot itself would hand the pool.

``executor_threads`` is the trap worth documenting: asyncio has ONE default executor per loop and
every ``asyncio.to_thread`` call in the process shares it, database work included. Unset must leave
the interpreter's executor alone so an installation that never sets the key behaves exactly as it
does today.
"""
from __future__ import annotations

import asyncio
import types

import pytest

from core.data.impl import nodeimpl

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NODES_SCHEMA = REPO_ROOT / "schemas" / "nodes_schema.yaml"
NODES_SAMPLE = REPO_ROOT / "samples" / "nodes.yaml"
MAIN_SAMPLE = REPO_ROOT / "samples" / "main.yaml"

#: The schema files the bot's own loader hands pykwalify for ``nodes.yaml``.
SCHEMA_FILES = ([str(NODES_SCHEMA)]
                + sorted(str(path) for path in (REPO_ROOT / "extensions").rglob("*_schema.yaml")))

#: A node block that satisfies everything the schema requires, so a case changes ONE thing.
HEAD = "Legion:\n  listen_address: 127.0.0.1\n  listen_port: 10042\n"
DATABASE_HEAD = HEAD + ("  database:\n"
                        "    url: postgresql://dcssb:***@localhost:5432/dcssb\n")

MASTER_URL = "postgresql://dcssb:***@localhost:5432/dcssb"
CLUSTER_URL = "postgresql://dcssb:***@localhost:5432/dcssb_nodes"
#: The cluster pool's size is main.yaml's own ``database.pool_max``, so no such key may exist here.
REMOVED_KEY = "pool_max" + "_cluster"


def _database_mapping() -> dict:
    """``nodes.yaml -> node -> database -> mapping`` — where the pool's keys are declared."""
    from ruamel.yaml import YAML

    document = YAML(typ="safe").load(NODES_SCHEMA.read_text(encoding="utf-8"))
    node = document["mapping"]["regex;(.+)"]["mapping"]
    return node["database"]["mapping"]


def _validate(text: str, tmp_path: Path) -> None:
    """Validate *text* as a ``nodes.yaml`` against the real schema, ``func:`` helpers stubbed."""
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
    Core(source_file=str(source), schema_files=SCHEMA_FILES,
         extensions=[str(extension)]).validate()


# ---------------------------------------------------------------- the declaration

def test_the_schema_declares_the_three_keys_inside_the_database_block():
    block = _database_mapping()
    for key in ("max_waiting", "num_workers", "executor_threads"):
        assert key in block, f"the closed database mapping does not declare {key}"
        assert str(block[key].get("desc", "")).strip(), f"{key} carries no description"


def test_max_waiting_is_an_int_from_zero_defaulting_to_zero():
    rule = _database_mapping()["max_waiting"]
    assert rule["type"] == "int"
    assert rule["nullable"] is False
    assert rule.get("default") == 0
    assert rule["range"] == {"min": 0}


@pytest.mark.parametrize("key", ["num_workers", "executor_threads"])
def test_the_optional_keys_are_nullable_ints_from_one_defaulting_to_null(key):
    rule = _database_mapping()[key]
    assert rule["type"] == "int"
    assert rule["nullable"] is True
    assert rule.get("default") is None, f"{key} must default to null (unset)"
    assert rule["range"] == {"min": 1}


def test_the_executor_description_names_the_shared_global_executor():
    """The trap has to be in the schema text: the executor is process-wide, not a database pool."""
    rule = _database_mapping()["executor_threads"]
    desc = str(rule["desc"]).lower()
    assert "default executor" in desc
    assert "to_thread" in desc, "the description has to name what runs on it"
    assert "shared" in desc and "not only database" in desc, \
        "the description has to say the executor is shared by every blocking call"
    assert str(rule.get("example", "")).strip()


# ---------------------------------------------------------------- the schema accepts them

def test_a_node_declaring_all_three_validates(tmp_path):
    _validate(DATABASE_HEAD + "    max_waiting: 8\n    num_workers: 3\n"
                              "    executor_threads: 7\n", tmp_path)


def test_an_explicit_null_is_accepted_for_the_optional_keys(tmp_path):
    _validate(DATABASE_HEAD + "    num_workers: null\n    executor_threads: null\n", tmp_path)


@pytest.mark.parametrize(("key", "value"), [
    ("max_waiting", "0"), ("max_waiting", "50"), ("num_workers", "1"),
    ("executor_threads", "1"), ("executor_threads", "64"),
])
def test_the_boundaries_are_accepted(key, value, tmp_path):
    _validate(DATABASE_HEAD + f"    {key}: {value}\n", tmp_path)


@pytest.mark.parametrize(("key", "value", "why"), [
    ("max_waiting", "-1", "less than min limit"),
    ("num_workers", "0", "less than min limit"),
    ("executor_threads", "0", "less than min limit"),
    ("num_workers", "2.5", "not of type 'int'"),
])
def test_the_schema_refuses_a_value_the_code_would_not_use(key, value, why, tmp_path):
    from pykwalify.errors import SchemaError

    with pytest.raises(SchemaError) as raised:
        _validate(DATABASE_HEAD + f"    {key}: {value}\n", tmp_path)
    assert key in str(raised.value)
    assert why in str(raised.value), f"{value} was refused for another reason: {raised.value}"


def test_a_node_without_the_keys_still_validates(tmp_path):
    """The control: every existing installation keeps validating untouched."""
    _validate(DATABASE_HEAD, tmp_path)


# ---------------------------------------------------------------- wired into the pool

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


def _node(locals_: dict, config: dict | None = None) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        name="Legion",
        locals=locals_,
        config=config or {"database": {"url": MASTER_URL}},
        log=_quiet_log(),
        get_database_urls=lambda: (CLUSTER_URL, MASTER_URL),
        _check_postgres_version=_no_check,
    )


def _build_pools(monkeypatch, locals_: dict, config: dict | None = None) -> dict[str, dict]:
    """Run ``NodeImpl.init_db`` with *locals_* and answer the pools' constructor kwargs."""
    _AsyncPool.seen = {}
    _SyncPool.seen = {}
    monkeypatch.setattr(nodeimpl.psycopg.AsyncConnection, "connect", _connect)
    monkeypatch.setattr(nodeimpl, "ConnectionPool", _SyncPool)
    monkeypatch.setattr(nodeimpl, "AsyncConnectionPool", _AsyncPool)
    nodeimpl._sync_pools.clear()
    asyncio.run(nodeimpl.NodeImpl.init_db(_node(locals_, config)))
    nodeimpl._sync_pools.clear()
    return {**_SyncPool.seen, **_AsyncPool.seen}


# ---------------------------------------------------------------- num_workers

def test_num_workers_is_half_of_pool_max_when_unset(monkeypatch):
    """Today's behaviour, preserved exactly: no ``num_workers`` key means ``pool_max // 2``."""
    pools = _build_pools(monkeypatch, {"database": {"url": MASTER_URL, "pool_max": 10}})
    assert pools["AsyncPool"]["num_workers"] == 5


def test_num_workers_defaults_to_half_of_the_implicit_pool_max(monkeypatch):
    """With neither key set the pool is 20 wide, so the worker count is 10."""
    pools = _build_pools(monkeypatch, {"database": {"url": MASTER_URL}})
    assert pools["AsyncPool"]["num_workers"] == 10


def test_a_configured_num_workers_is_honoured(monkeypatch):
    pools = _build_pools(monkeypatch, {"database": {"url": MASTER_URL, "pool_max": 10,
                                                    "num_workers": 3}})
    assert pools["AsyncPool"]["num_workers"] == 3


# ---------------------------------------------------------------- max_waiting

def test_max_waiting_reaches_the_pool_unchanged(monkeypatch):
    pools = _build_pools(monkeypatch, {"database": {"url": MASTER_URL, "max_waiting": 7}})
    assert pools["AsyncPool"]["max_waiting"] == 7


def test_an_absent_max_waiting_leaves_the_pool_at_zero(monkeypatch):
    """0 is "unlimited" in psycopg_pool and today's behaviour; absence must keep it."""
    pools = _build_pools(monkeypatch, {"database": {"url": MASTER_URL}})
    assert pools["AsyncPool"]["max_waiting"] == 0


# ---------------------------------------------------------------- executor_threads

async def _install(database: dict):
    nodeimpl.install_default_executor(database)
    return asyncio.get_running_loop()._default_executor


def _run_executor(database: dict):
    """The loop's default executor after the node's startup installed it (or left it alone)."""
    return asyncio.run(_install(database))


def test_an_unset_executor_threads_installs_no_default_executor():
    """The interpreter's executor stays in place: ``_default_executor`` is still None."""
    executor = _run_executor({})
    assert executor is None, "an unset executor_threads must not install an executor"


def test_an_unset_executor_threads_leaves_an_existing_executor_alone():
    """A loop that already carries an executor keeps it — we touch nothing when unset."""
    import concurrent.futures

    async def scenario():
        loop = asyncio.get_running_loop()
        mine = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        loop.set_default_executor(mine)
        nodeimpl.install_default_executor({"executor_threads": None})
        return loop._default_executor is mine

    assert asyncio.run(scenario()) is True


def test_the_node_startup_installs_the_executor():
    """Wiring pin: ``__aenter__`` must call the installer, and before the plugin install."""
    import inspect

    source = inspect.getsource(nodeimpl.NodeImpl.__aenter__)
    assert "install_default_executor(" in source, \
        "nothing in the node's startup sizes the default executor"
    assert source.index("install_default_executor(") < source.index("_install_plugins("), \
        "the executor has to be sized before the first asyncio.to_thread call"


def test_a_configured_executor_threads_sizes_the_default_executor():
    executor = _run_executor({"executor_threads": 7})
    assert executor is not None, "executor_threads was set but no executor was installed"
    assert executor._max_workers == 7


def test_the_installed_executor_threads_are_named():
    """The threads are discoverable in a stack dump: prefixed ``dcssb``, not ``asyncio_0``."""
    executor = _run_executor({"executor_threads": 3})
    assert executor is not None
    assert executor._thread_name_prefix == nodeimpl.EXECUTOR_THREAD_PREFIX == "dcssb"


# ---------------------------------------------------------------- control: the ladder

def test_the_pool_timeout_ladder_still_resolves_from_the_node_level(monkeypatch):
    """``pool_timeout`` sits one level UP and must not move into the database block."""
    assert "pool_timeout" not in _database_mapping()
    pools = _build_pools(monkeypatch, {"database": {"url": MASTER_URL}, "pool_timeout": 25.0})
    assert pools["AsyncPool"]["timeout"] == 25.0


# ------------------------------------------------- the other pools' sizes are configurable

def test_the_schema_declares_pool_max_sync_beside_pool_max_and_no_cluster_size():
    block = _database_mapping()
    assert "pool_max_sync" in block, "the closed database mapping does not declare pool_max_sync"
    assert str(block["pool_max_sync"].get("desc", "")).strip(), "pool_max_sync carries no description"
    assert REMOVED_KEY not in block, "the cluster pool is sized by main.yaml's own pool_max"


def test_pool_max_sync_is_a_nullable_int_from_one_with_no_injected_default():
    """Unset must stay unset: the size is derived from ``pool_max`` by the node, not the schema."""
    rule = _database_mapping()["pool_max_sync"]

    assert rule["type"] == "int"
    assert rule["nullable"] is True
    assert rule.get("default") is None, "pool_max_sync must carry no default; its size is derived"
    assert rule["range"] == {"min": 1}


@pytest.mark.parametrize("value", [1, 40])
def test_a_node_declaring_pool_max_sync_validates(value, tmp_path):
    _validate(DATABASE_HEAD + f"    pool_max_sync: {value}\n", tmp_path)


def test_the_schema_refuses_a_pool_max_sync_the_code_would_not_use(tmp_path):
    from pykwalify.errors import SchemaError

    with pytest.raises(SchemaError) as raised:
        _validate(DATABASE_HEAD + "    pool_max_sync: 0\n", tmp_path)
    assert "pool_max_sync" in str(raised.value)
    assert "less than min limit" in str(raised.value), \
        f"0 was refused for another reason: {raised.value}"


def test_the_node_builds_the_sync_pool_from_pool_max_sync_and_derives_ten(monkeypatch):
    assert _build_pools(monkeypatch, {"database": {"url": MASTER_URL}})["SyncPool"]["max_size"] == 10
    assert _build_pools(monkeypatch,
                        {"database": {"url": MASTER_URL, "pool_max_sync": 6}})["SyncPool"]["max_size"] == 6


def test_the_node_builds_the_cluster_pool_from_main_yamls_own_pool_max(monkeypatch):
    from core.const import DEFAULT_POOL_MAX

    default = _build_pools(monkeypatch, {"database": {"url": MASTER_URL}})
    configured = _build_pools(
        monkeypatch, {"database": {"url": MASTER_URL}},
        config={"database": {"url": CLUSTER_URL, "pool_max": 7}})

    assert "ClusterPool" in default, "the harness is federated, so the cluster pool exists"
    assert default["ClusterPool"]["max_size"] == DEFAULT_POOL_MAX
    assert configured["ClusterPool"]["max_size"] == 7


def test_the_shipped_samples_document_the_two_pool_sizes(tmp_path):
    nodes_text = NODES_SAMPLE.read_text(encoding="utf-8")
    main_text = MAIN_SAMPLE.read_text(encoding="utf-8")

    sync = [line for line in nodes_text.splitlines()
            if line.lstrip().lstrip("#").lstrip().startswith("pool_max_sync:")]
    assert sync, "samples/nodes.yaml no longer documents pool_max_sync"
    assert REMOVED_KEY not in nodes_text, \
        "samples/nodes.yaml must not document a cluster pool size"
    assert REMOVED_KEY not in main_text, \
        "samples/main.yaml must not document a cluster pool size of its own"
    cluster = [line for line in main_text.splitlines()
               if line.lstrip().startswith("pool_max:")]
    assert cluster, "samples/main.yaml no longer documents pool_max"
    assert "clusterpool" in " ".join(cluster).lower(), \
        "samples/main.yaml has to say that its pool_max also sizes the federation pool"
    _validate(nodes_text, tmp_path)


# ---------------------------------------------------------------- sample + catalogs

def test_the_shipped_sample_documents_the_three_keys(tmp_path):
    text = NODES_SAMPLE.read_text(encoding="utf-8")
    for key in ("max_waiting", "num_workers", "executor_threads"):
        explained = [line for line in text.splitlines()
                     if line.lstrip().lstrip("#").lstrip().startswith(f"{key}:")]
        assert explained, f"the sample no longer documents {key}"
    _validate(text, tmp_path)


def test_the_schema_catalogs_are_in_step_for_every_locale():
    """A new key with no catalog entry is exactly what ``--check`` exists for."""
    from services.webservice import schema_i18n

    assert schema_i18n.main(["--check"]) == 0, \
        "run `python3 -m services.webservice.schema_i18n`"
