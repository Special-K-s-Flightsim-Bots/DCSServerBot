"""The database pool's acquisition wait: 20 s by default, 30 s on ``slow_system``, configurable.

``NodeImpl.init_db`` builds three pools — the sync pool, the async pool and the cluster pool — from
ONE timeout value. That value has to sit above ``connect_timeout`` (10 s) and below the ServiceBus
watchdog (60 s), so a stalled database times out as a pool wait and is reported as one instead of
looking like a hung event listener.

These pins run the real pool-building block against stand-in pool factories that record the
``timeout`` every pool was constructed with, so they read the number the bot itself would use.
"""
from __future__ import annotations

import asyncio
import types

import pytest

from core.data.impl import nodeimpl

MASTER_URL = "postgresql://dcssb:***@localhost:5432/dcssb"
CLUSTER_URL = "postgresql://dcssb:***@localhost:5432/dcssb_nodes"

#: The waits the ladder fixes around the pool: psycopg's per-connection connect timeout, and the
#: ServiceBus watchdog that cancels a listener.
CONNECT_TIMEOUT = 10.0
BUS_WATCHDOG = 60.0


class _SyncPool:
    """Stands in for ``psycopg_pool.ConnectionPool``; records the ``timeout`` it was built with."""

    seen: list[float] = []

    @staticmethod
    def check_connection(conn) -> bool:
        return True

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        _SyncPool.seen.append(kwargs["timeout"])

    def open(self) -> None:
        return None


class _AsyncPool:
    """Stands in for ``psycopg_pool.AsyncConnectionPool``; records the ``timeout`` it was built with."""

    seen: list[float] = []

    @staticmethod
    def check_connection(conn) -> bool:
        return True

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        _AsyncPool.seen.append(kwargs["timeout"])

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


def _build_pools(monkeypatch, locals_: dict) -> tuple[list[float], list[float]]:
    """Run ``NodeImpl.init_db`` with *locals_* and answer the timeouts the pools were built with.

    The URLs differ in path, so the cluster pool is built as a separate pool (federation) and every
    one of the three pools is observed. Answers ``(sync pool timeouts, async pool timeouts)``.
    """
    _SyncPool.seen = []
    _AsyncPool.seen = []
    monkeypatch.setattr(nodeimpl.psycopg.AsyncConnection, "connect", _connect)
    monkeypatch.setattr(nodeimpl, "ConnectionPool", _SyncPool)
    monkeypatch.setattr(nodeimpl, "AsyncConnectionPool", _AsyncPool)
    nodeimpl._sync_pools.clear()
    node = types.SimpleNamespace(
        name="Legion",
        locals=locals_,
        config={"database": {"url": MASTER_URL}},
        log=_quiet_log(),
        get_database_urls=lambda: (CLUSTER_URL, MASTER_URL),
        _check_postgres_version=_no_check,
    )
    asyncio.run(nodeimpl.NodeImpl.init_db(node))
    nodeimpl._sync_pools.clear()
    return list(_SyncPool.seen), list(_AsyncPool.seen)


def _pool_timeouts(monkeypatch, locals_: dict) -> set[float]:
    """Every pool the node builds, as the single value they must all share."""
    sync, pools = _build_pools(monkeypatch, locals_)
    assert len(sync) == 1, f"the sync pool was built {len(sync)} times"
    assert len(pools) == 2, f"a federated node builds the async and the cluster pool, got {len(pools)}"
    assert set(pools) == set(sync), f"the pools disagree: sync {sync}, async/cluster {pools}"
    return set(sync) | set(pools)


# --------------------------------------------------------------------- the default and slow_system

def test_the_pool_wait_is_20_seconds_by_default(monkeypatch):
    assert _pool_timeouts(monkeypatch, {"database": {"url": MASTER_URL}}) == {20.0}


def test_the_pool_wait_is_30_seconds_on_a_slow_system(monkeypatch):
    assert _pool_timeouts(monkeypatch, {"database": {"url": MASTER_URL},
                                        "slow_system": True}) == {30.0}


def test_a_node_that_states_slow_system_false_keeps_the_default(monkeypatch):
    assert _pool_timeouts(monkeypatch, {"database": {"url": MASTER_URL},
                                        "slow_system": False}) == {20.0}


# --------------------------------------------------------------------- the configured value

def test_a_configured_pool_timeout_is_honoured(monkeypatch):
    assert _pool_timeouts(monkeypatch, {"database": {"url": MASTER_URL},
                                        "pool_timeout": 25.0}) == {25.0}


def test_a_configured_pool_timeout_above_the_slow_floor_wins_on_a_slow_system(monkeypatch):
    assert _pool_timeouts(monkeypatch, {"database": {"url": MASTER_URL},
                                        "pool_timeout": 40.0,
                                        "slow_system": True}) == {40.0}


def test_the_slow_floor_lifts_a_configured_value_that_is_below_it(monkeypatch):
    assert _pool_timeouts(monkeypatch, {"database": {"url": MASTER_URL},
                                        "pool_timeout": 25.0,
                                        "slow_system": True}) == {30.0}


@pytest.mark.parametrize("configured", [90.0, 180.0, 10_000])
def test_the_ceiling_caps_a_configured_value(monkeypatch, configured):
    """180 s — or anything above the watchdog — is never handed to a pool."""
    timeouts = _pool_timeouts(monkeypatch, {"database": {"url": MASTER_URL},
                                            "pool_timeout": configured})
    assert len(timeouts) == 1
    (timeout,) = timeouts
    assert timeout < BUS_WATCHDOG, f"the pool wait {timeout}s outlives the {BUS_WATCHDOG}s watchdog"


@pytest.mark.parametrize("configured", [1, 0, -5])
def test_the_floor_keeps_the_pool_wait_above_the_connect_timeout(monkeypatch, configured):
    timeouts = _pool_timeouts(monkeypatch, {"database": {"url": MASTER_URL},
                                            "pool_timeout": configured})
    assert len(timeouts) == 1
    (timeout,) = timeouts
    assert timeout > CONNECT_TIMEOUT, f"the pool wait {timeout}s undercuts connect_timeout"


@pytest.mark.parametrize("configured", ["soon", None, "", [20]])
def test_a_pool_timeout_that_is_not_a_number_falls_back_to_the_default(monkeypatch, configured):
    assert _pool_timeouts(monkeypatch, {"database": {"url": MASTER_URL},
                                        "pool_timeout": configured}) == {20.0}


# --------------------------------------------------------------------- the ladder holds

def test_the_ladder_connect_pool_watchdog_is_ordered():
    """connect_timeout (10) < pool wait (20) < watchdog (60) — the three numbers named in the code."""
    assert nodeimpl.POOL_TIMEOUT_DEFAULT == 20.0
    assert nodeimpl.POOL_TIMEOUT_SLOW == 30.0
    assert CONNECT_TIMEOUT < nodeimpl.POOL_TIMEOUT_MIN <= nodeimpl.POOL_TIMEOUT_DEFAULT
    assert nodeimpl.POOL_TIMEOUT_SLOW <= nodeimpl.POOL_TIMEOUT_MAX < BUS_WATCHDOG
