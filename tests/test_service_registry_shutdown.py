"""``ServiceRegistry.shutdown()``: one failing stop must not abort the stop order.

The order is the property under test, so every case asserts the recorded SEQUENCE of ``stop()``
calls — never a count. A teardown that stops two of three services and clears its maps is a
process exiting half-wired; the pins below hold the whole contract:

* all three stop, in the reverse dependency order the topological sort prescribes;
* one service raising does not keep the ones after it from stopping, and the failure is logged
  once at ERROR naming the class;
* three services raising still end in ``- Services stopped.``;
* the singleton and proxy maps are emptied either way.

The stub services are real ``Service`` subclasses registered through the registry's own
``register()`` path and instantiated through ``new()``, so what is driven is the production object
graph rather than a stand-in. The registry's class-level tables are process state: the fixture
snapshots and restores them.
"""
from __future__ import annotations

import copy
import logging
import types

import pytest

from core.services.base import Service
from core.services.registry import ServiceRegistry

LOG = "core.services.registry.ServiceRegistry"

#: The class-level tables ``shutdown()`` reads or clears, plus the identity of the registry.
MUTABLE_TABLES = ("_registry", "_deps", "_rev_deps", "_singletons", "_proxies", "_master_only",
                  "_agent_only", "_plugins")


class StubService(Service):
    """A registry service that records its own stop call and can be told to fail."""

    events: list[str] = []

    def __init__(self, node, name=None):
        super().__init__(node, name)
        self.running = True

    async def stop(self, *args, **kwargs):
        StubService.events.append(type(self).__name__)
        if type(self).__name__ in FAILING:
            raise ValueError("refused to stop")
        self.running = False


class StubAlpha(StubService):
    """No dependency — the last service in the shutdown order."""


class StubBeta(StubService):
    """Depends on alpha — stopped after the services that depend on it, before alpha."""


class StubGamma(StubService):
    """Depends on beta — first in the shutdown order."""

#: The three stubs, as the registry holds them.
STUBS = (StubAlpha, StubBeta, StubGamma)
#: The reverse dependency order ``shutdown()`` must walk: dependents first, dependencies last.
STOP_ORDER = ["StubGamma", "StubBeta", "StubAlpha"]
#: The stub classes whose ``stop()`` raises in the current test.
FAILING: set[str] = set()


@pytest.fixture
def registry(tmp_path):
    """The registry with only the three stubs registered, and every stub running.

    The registry's tables are class-level process state, so they are snapshotted here and restored
    afterwards; a worker running this file next to others keeps its isolation.
    """
    saved = {name: copy.copy(getattr(ServiceRegistry, name)) for name in MUTABLE_TABLES}
    saved_instance, saved_node, saved_log = (ServiceRegistry._instance, ServiceRegistry._node,
                                             ServiceRegistry._log)

    for name in MUTABLE_TABLES:
        getattr(ServiceRegistry, name).clear()

    node = types.SimpleNamespace(pool=None, apool=None, config={}, config_dir=str(tmp_path),
                                 master=True, plugins=[])
    ServiceRegistry._instance = None
    ServiceRegistry._node = node
    ServiceRegistry._log = logging.getLogger(LOG)
    StubService.events = []
    FAILING.clear()

    ServiceRegistry.register()(StubAlpha)
    ServiceRegistry.register(depends_on=[StubAlpha])(StubBeta)
    ServiceRegistry.register(depends_on=[StubBeta])(StubGamma)
    for stub in STUBS:
        ServiceRegistry.new(stub)

    try:
        yield types.SimpleNamespace(node=node, events=StubService.events)
    finally:
        for name, values in saved.items():
            table = getattr(ServiceRegistry, name)
            table.clear()
            table.update(values)
        ServiceRegistry._instance = saved_instance
        ServiceRegistry._node = saved_node
        ServiceRegistry._log = saved_log
        StubService.events = []
        FAILING.clear()


def _records(caplog, level=None) -> list[str]:
    """The log messages the registry's own logger emitted, optionally narrowed to one level."""
    return [record.getMessage() for record in caplog.records
            if record.name == LOG and (level is None or record.levelno == level)]


def _error_records(caplog) -> list[logging.LogRecord]:
    """The ERROR records the registry's own logger emitted."""
    return [record for record in caplog.records
            if record.name == LOG and record.levelno == logging.ERROR]


def _set_failures(*names: str) -> None:
    """Make exactly the named stub classes raise from ``stop()``."""
    FAILING.clear()
    FAILING.update(names)


# ── 1. the ordinary path ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_shutdown_stops_all_three_in_the_reverse_dependency_order(registry, caplog):
    """Three clean stops: the recorded ORDER is dependents-first, and the final line is logged."""
    with caplog.at_level(logging.INFO, logger=LOG):
        await ServiceRegistry.shutdown()

    assert registry.events == STOP_ORDER, \
        f"the stop order was not the reverse dependency order: {registry.events}"
    messages = _records(caplog)
    assert messages.count("- Stopping Services...") == 1, messages
    assert messages.count("- Services stopped.") == 1, messages
    assert _records(caplog, logging.ERROR) == [], \
        f"a clean shutdown logged an error: {_records(caplog, logging.ERROR)}"


# ── 2. one failure in the middle of the order ─────────────────────────────

@pytest.mark.asyncio
async def test_a_failing_stop_does_not_abort_the_rest_of_the_order(registry, caplog):
    """Beta raises: gamma already stopped, alpha must still be stopped, one ERROR names beta."""
    _set_failures("StubBeta")

    with caplog.at_level(logging.INFO, logger=LOG):
        # Returns without raising: the failure is a log line, not a propagated exception.
        await ServiceRegistry.shutdown()

    assert registry.events == STOP_ORDER, \
        f"the stop order was cut short at the failure: {registry.events}"
    errors = _records(caplog, logging.ERROR)
    assert len(errors) == 1, f"expected exactly one ERROR record: {errors}"
    assert "Service StubBeta" in errors[0], f"the ERROR does not name the failing service: {errors[0]}"
    assert "refused to stop" in errors[0], errors[0]
    assert all(record.exc_info for record in _error_records(caplog)), \
        "the stop failure was logged without a traceback"
    assert _records(caplog).count("- Services stopped.") == 1, _records(caplog)


# ── 3. every stop fails ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_all_three_raising_still_reach_the_final_log_line(registry, caplog):
    """Nothing can stop: three ERROR records, and the operator still sees the closing line."""
    _set_failures(*STOP_ORDER)

    with caplog.at_level(logging.INFO, logger=LOG):
        await ServiceRegistry.shutdown()

    assert registry.events == STOP_ORDER, f"a raising stop was not attempted in order: {registry.events}"
    errors = _records(caplog, logging.ERROR)
    assert len(errors) == 3, f"expected one ERROR per service: {errors}"
    for name in STOP_ORDER:
        assert any(name in message for message in errors), f"no ERROR names {name}: {errors}"
    assert _records(caplog).count("- Services stopped.") == 1, _records(caplog)


# ── 4. the maps are emptied either way ────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [(), ("StubBeta",)], ids=["clean", "one-failure"])
async def test_shutdown_empties_the_singleton_and_proxy_maps(registry, failing):
    """Both maps are cleared after a shutdown that stops cleanly AND after one that raised."""
    # A populated proxy map: the clear must be what empties it, not that it was never filled.
    ServiceRegistry._proxies[StubAlpha] = object()
    _set_failures(*failing)

    await ServiceRegistry.shutdown()

    assert ServiceRegistry._singletons == {}, \
        f"the singleton map survived the shutdown: {ServiceRegistry._singletons}"
    assert ServiceRegistry._proxies == {}, \
        f"the proxy map survived the shutdown: {ServiceRegistry._proxies}"
