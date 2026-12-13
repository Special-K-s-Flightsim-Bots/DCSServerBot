"""``getMissionUpdate`` must not hold the bus pipeline or defeat its own throttle.

The handler used to await ``cloud_register`` inside the per-server message queue and write its
timestamp only after the await returned. A registration that never returned therefore blocked every
other event of that server for the 60 s ServiceBus watchdog, and the cancellation that followed left
the throttle expired, so the next ``getMissionUpdate`` fired again — once a minute, forever.

These pins drive the real handler with a server whose ``run_on_extension`` hangs, and assert the four
contracts: the handler returns at once, a second update while the attempt is in flight starts nothing,
the throttle survives a cancelled attempt, and a ``ValueError`` (disabled extension) is still detected,
still throttles, and still releases the in-flight guard.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import pytest

from plugins.cloud.listener import CloudListener

LOGGER = "test.cloud.mission_throttle"

#: the handler's own interval, restated here so a silent change to it fails this file
THROTTLE_SECONDS = 240

#: the qualname fragment of the scheduled registration coroutine
REGISTER_CORO = "_cloud_register_mission"


# --------------------------------------------------------------------------- stubs


class FakeExtension:
    """``run_on_extension`` seam: counts the calls and answers by the chosen behaviour."""

    def __init__(self, behaviour: str = "hang"):
        self.behaviour = behaviour
        self.calls: list[tuple[str, str]] = []
        self.hold = asyncio.Event()

    async def __call__(self, extension: str, method: str, **kwargs):
        self.calls.append((extension, method))
        if self.behaviour == "hang":
            await self.hold.wait()
        elif self.behaviour == "value_error":
            raise ValueError("Cloud extension is not loaded")
        elif self.behaviour == "boom":
            raise RuntimeError("cloud agent unreachable")
        return None


class FakeServer:
    def __init__(self, name: str, extension: FakeExtension):
        self.name = name
        self.run_on_extension = extension


def build(behaviour: str = "hang"):
    """A ``CloudListener`` carrying only what the handler reads, plus its fake server."""
    listener = object.__new__(CloudListener)
    listener.plugin_name = "cloud"
    listener.log = logging.getLogger(LOGGER)
    listener.updates = {}
    listener.registering = set()
    extension = FakeExtension(behaviour)
    return listener, FakeServer("DCS-1", extension), extension


def ago(seconds: float) -> datetime:
    """A timestamp ``seconds`` in the past, as the handler writes them."""
    return datetime.now(tz=timezone.utc) - timedelta(seconds=seconds)


def expired(listener, server) -> None:
    """Put the throttle past its interval, so the next update is due."""
    listener.updates[server.name] = ago(THROTTLE_SECONDS + 60)


async def update(listener, server, limit: float = 2.0) -> float:
    """Drive the handler; it must return on its own within ``limit`` s. Returns the elapsed time."""
    started = time.perf_counter()
    await asyncio.wait_for(CloudListener.getMissionUpdate.callback(listener, server, {}), timeout=limit)
    return time.perf_counter() - started


async def settle(turns: int = 20) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


def in_flight() -> list[asyncio.Task]:
    """Every scheduled registration still running on this loop."""
    return [task for task in asyncio.all_tasks()
            if REGISTER_CORO in getattr(task.get_coro(), "__qualname__", "")]


async def drain() -> None:
    """End every scheduled registration so no task leaks into the next test."""
    tasks = in_flight()
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await settle()


# --------------------------------------------------------------------------- pins


@pytest.mark.asyncio
async def test_a_hung_registration_does_not_hold_the_handler():
    listener, server, extension = build("hang")
    expired(listener, server)
    before = listener.updates[server.name]

    elapsed = await update(listener, server)

    assert elapsed < 1.0, f"the handler held the pipeline for {elapsed:.3f} s"
    assert len(in_flight()) == 1, "the registration is scheduled, not awaited"
    await settle()
    assert extension.calls == [("Cloud", "cloud_register")]
    assert listener.updates[server.name] > before + timedelta(seconds=THROTTLE_SECONDS - 1), \
        "the stamp must be written before the registration is attempted"
    await drain()


@pytest.mark.asyncio
async def test_a_second_update_while_the_attempt_runs_starts_no_second_call():
    listener, server, extension = build("hang")
    expired(listener, server)
    await update(listener, server)
    await settle()
    assert len(in_flight()) == 1

    listener.updates[server.name] = ago(THROTTLE_SECONDS + 60)
    await update(listener, server)
    await settle()
    assert len(extension.calls) == 1, "the in-flight guard must swallow the second update"
    assert len(in_flight()) == 1
    await drain()


@pytest.mark.asyncio
async def test_the_throttle_survives_a_cancelled_attempt():
    listener, server, extension = build("hang")
    expired(listener, server)
    await update(listener, server)
    await settle()

    await drain()
    assert server.name not in listener.registering, "the guard is released when the attempt ends"

    listener.updates[server.name] = ago(100)
    await update(listener, server)
    await settle()
    assert extension.calls == [("Cloud", "cloud_register")], \
        "100 s after a cancelled attempt is inside the 240 s throttle"
    assert in_flight() == []


@pytest.mark.asyncio
async def test_a_timed_out_attempt_logs_the_server_and_releases_the_guard(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    listener, server, extension = build("hang")
    listener.REGISTER_TIMEOUT = 0.05
    expired(listener, server)

    await update(listener, server)
    tasks = in_flight()
    assert len(tasks) == 1
    await asyncio.wait_for(tasks[0], timeout=2.0)

    warnings = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert any(server.name in line for line in warnings), warnings
    assert server.name not in listener.registering

    stamp = listener.updates[server.name] = ago(THROTTLE_SECONDS + 60)
    await update(listener, server)
    tasks = in_flight()
    assert len(tasks) == 1, "a released guard lets a later update register again"
    await asyncio.wait_for(tasks[0], timeout=2.0)
    assert len(extension.calls) == 2
    assert listener.updates[server.name] > stamp
    await drain()


@pytest.mark.asyncio
async def test_a_failing_registration_logs_the_server_and_releases_the_guard(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    listener, server, extension = build("boom")
    expired(listener, server)

    await update(listener, server)
    await settle()

    warnings = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert any(server.name in line and "cloud agent unreachable" in line for line in warnings), warnings
    assert server.name not in listener.registering
    await drain()


@pytest.mark.asyncio
async def test_a_disabled_extension_is_still_detected(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    listener, server, extension = build("value_error")
    expired(listener, server)
    before = listener.updates[server.name]

    await update(listener, server)
    await settle()

    lines = [record.getMessage() for record in caplog.records]
    assert "Cloud extension disabled, no cloud registration sent." in lines, lines
    assert listener.updates[server.name] > before + timedelta(seconds=THROTTLE_SECONDS - 1)
    assert server.name not in listener.registering, "a disabled extension releases the guard"

    listener.updates[server.name] = ago(THROTTLE_SECONDS + 60)
    await update(listener, server)
    await settle()
    assert len(extension.calls) == 2, "the next interval registers again"
    await drain()


@pytest.mark.asyncio
async def test_the_first_update_only_stamps_and_sends_nothing():
    listener, server, extension = build("hang")
    await update(listener, server)
    await settle()

    assert extension.calls == []
    assert listener.updates[server.name] is not None
    assert in_flight() == []
