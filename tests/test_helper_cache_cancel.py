"""Cancelled-waiter contract of the in-flight coalescing in the async cache decorators.

When a waiter's ``await fut`` is cancelled during shutdown, the shared future is cancelled before the
producer finishes. The producer must still fill the cache and must not raise ``InvalidStateError``
from ``fut.set_result`` / ``fut.set_exception`` (the loop would report the producer task as an
unretrieved exception).
"""
from __future__ import annotations

import asyncio
import gc
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from core.utils.helper import async_cache, cache_with_expiration  # noqa: E402


def _capture_loop_errors(loop: asyncio.AbstractEventLoop) -> list[dict]:
    errors: list[dict] = []
    loop.set_exception_handler(lambda _loop, context: errors.append(context))
    return errors


async def _drain(loop: asyncio.AbstractEventLoop, errors: list[dict]) -> None:
    for _ in range(5):
        await asyncio.sleep(0.01)
    gc.collect()
    await asyncio.sleep(0.01)


def test_cache_with_expiration_waiter_cancelled_producer_still_caches():
    async def main():
        loop = asyncio.get_running_loop()
        errors = _capture_loop_errors(loop)
        gate = asyncio.Event()
        calls = 0

        @cache_with_expiration(60)
        async def slow(x):
            nonlocal calls
            calls += 1
            await gate.wait()
            return x * 2

        waiter = asyncio.create_task(slow(5))
        await asyncio.sleep(0.01)
        waiter.cancel()
        try:
            await waiter
        except asyncio.CancelledError:
            pass
        gate.set()
        await _drain(loop, errors)

        assert errors == [], [c.get("message") for c in errors]
        assert await slow(5) == 10
        assert calls == 1, "the cache must still have received the producer's value"

    asyncio.run(main())


def test_cache_with_expiration_waiter_cancelled_producer_raises_quietly():
    async def main():
        loop = asyncio.get_running_loop()
        errors = _capture_loop_errors(loop)
        gate = asyncio.Event()
        calls = 0

        @cache_with_expiration(60)
        async def boom():
            nonlocal calls
            calls += 1
            await gate.wait()
            raise RuntimeError("producer failed")

        waiter = asyncio.create_task(boom())
        await asyncio.sleep(0.01)
        waiter.cancel()
        try:
            await waiter
        except asyncio.CancelledError:
            pass
        gate.set()
        await _drain(loop, errors)

        assert errors == [], [c.get("message") for c in errors]
        assert calls == 1
        # No cache entry was written for the failure, so the next call re-runs the function.
        with_raised = False
        try:
            gate.set()
            await boom()
        except RuntimeError:
            with_raised = True
        assert with_raised

    asyncio.run(main())


def test_async_cache_waiter_cancelled_producer_still_caches():
    async def main():
        loop = asyncio.get_running_loop()
        errors = _capture_loop_errors(loop)
        gate = asyncio.Event()
        calls = 0

        @async_cache
        async def slow(x):
            nonlocal calls
            calls += 1
            await gate.wait()
            return x * 3

        waiter = asyncio.create_task(slow(5))
        await asyncio.sleep(0.01)
        waiter.cancel()
        try:
            await waiter
        except asyncio.CancelledError:
            pass
        gate.set()
        await _drain(loop, errors)

        assert errors == [], [c.get("message") for c in errors]
        assert await slow(5) == 15
        assert calls == 1, "the cache must still have received the producer's value"

    asyncio.run(main())


def test_async_cache_waiter_cancelled_producer_raises_quietly():
    async def main():
        loop = asyncio.get_running_loop()
        errors = _capture_loop_errors(loop)
        gate = asyncio.Event()
        calls = 0

        @async_cache
        async def boom():
            nonlocal calls
            calls += 1
            await gate.wait()
            raise RuntimeError("producer failed")

        waiter = asyncio.create_task(boom())
        await asyncio.sleep(0.01)
        waiter.cancel()
        try:
            await waiter
        except asyncio.CancelledError:
            pass
        gate.set()
        await _drain(loop, errors)

        assert errors == [], [c.get("message") for c in errors]
        assert calls == 1
        with_raised = False
        try:
            gate.set()
            await boom()
        except RuntimeError:
            with_raised = True
        assert with_raised

    asyncio.run(main())
