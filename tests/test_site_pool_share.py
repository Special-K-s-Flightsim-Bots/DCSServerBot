"""The public site's SHARE of the database pool.

The site and the bot read from one pool (``ServiceBus.apool``). A page that reads through the bare
pool can therefore hold every connection of it — which is what a burst of replay-library loads did:
its filtered count is a multi-second scan, and thirty of those leave the bot's own database work
waiting on the pool's timeout.

``site_pages.pool()`` now answers a view bounded to :data:`site_pages.SITE_POOL_SHARE` connections
at a time. These pins are about that bound only: the number, the release on an exception, and the
re-entrancy that keeps a read calling another read from deadlocking on its own slot.
"""
from __future__ import annotations

import asyncio

import pytest

from services.webservice import site_pages


class CountingPool:
    """A pool double that records how many connections are held at once."""

    def __init__(self):
        self.active = 0
        self.most = 0
        self.opened = 0

    def connection(self):
        return _Hold(self)


class _Hold:
    def __init__(self, pool: CountingPool):
        self._pool = pool

    async def __aenter__(self):
        self._pool.active += 1
        self._pool.opened += 1
        self._pool.most = max(self._pool.most, self._pool.active)
        await asyncio.sleep(0)          # a real connection waits here too
        return object()

    async def __aexit__(self, *exc):
        self._pool.active -= 1
        return False


@pytest.fixture(autouse=True)
def fresh_slots():
    """Every test starts with its own slot counter (the module's one is created on first use)."""
    site_pages._site_slots = None
    yield
    site_pages._site_slots = None


@pytest.mark.asyncio
async def test_the_site_never_holds_more_than_its_share():
    """Twenty concurrent site reads take at most SITE_POOL_SHARE connections, and all finish."""
    pool = CountingPool()
    site_pages._site_slots = asyncio.Semaphore(3)
    bounded = site_pages._SharedPool(pool)

    async def read():
        async with bounded.connection():
            await asyncio.sleep(0.01)

    await asyncio.gather(*(read() for _ in range(20)))

    assert pool.most <= 3, "the share is a ceiling, not a suggestion"
    assert pool.opened == 20, "every read still got its connection"


@pytest.mark.asyncio
async def test_a_nested_read_does_not_wait_for_a_slot_it_holds():
    """A read that calls another read passes through: one slot, two connections, no deadlock.

    Without this, a page whose read calls a second read would wait for a slot that can only be
    released after its own second read returns — a deadlock at SITE_POOL_SHARE, not a bound.
    """
    pool = CountingPool()
    site_pages._site_slots = asyncio.Semaphore(1)   # the hardest case: ONE slot
    bounded = site_pages._SharedPool(pool)

    async def outer():
        async with bounded.connection():
            async with bounded.connection():          # the nested read
                await asyncio.sleep(0)

    await asyncio.wait_for(outer(), timeout=2)

    assert pool.most == 2, "nested reads still take their OWN connection from the pool"


@pytest.mark.asyncio
async def test_a_failing_read_gives_its_slot_back():
    """An exception inside the block releases the slot — the next reads are not locked out."""
    pool = CountingPool()
    site_pages._site_slots = asyncio.Semaphore(1)
    bounded = site_pages._SharedPool(pool)

    with pytest.raises(RuntimeError):
        async with bounded.connection():
            raise RuntimeError("the read failed")

    async with asyncio.timeout(1):
        async with bounded.connection():
            pass
    assert pool.active == 0, "no connection is left held"


def test_pool_answers_the_bounded_view_and_not_the_raw_pool(monkeypatch):
    """The seam the pages use is the bounded view; ``None`` before the bus is up stays ``None``."""
    raw = object()

    class Bus:
        apool = raw

    import core.services.registry as registry_module

    monkeypatch.setattr(registry_module.ServiceRegistry, "get",
                        classmethod(lambda cls, service: Bus()))

    view = site_pages.pool()

    assert isinstance(view, site_pages._SharedPool)
    assert view._pool is raw, "the view wraps the process's own pool, it does not replace it"


def test_no_pool_before_the_bus_is_up(monkeypatch):
    """A site rendered before the bus exists answers ``None`` (its own empty state)."""
    import core.services.registry as registry_module

    def boom(cls, service):
        raise RuntimeError("no bus yet")

    monkeypatch.setattr(registry_module.ServiceRegistry, "get", classmethod(boom))

    assert site_pages.pool() is None
