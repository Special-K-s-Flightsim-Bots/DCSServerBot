"""The cached pilot-progress read: one build per (site, pilot, period, server set) per window.

WHAT THIS SUITE PINS. ``site_reads.pilot_progress`` walks the pilot's whole event stream and
reconstructs the flights from it, so it is the expensive half of a player page. The cache around it
is only correct if:

* two views of one pilot pay for the read ONCE and get equal answers;
* every input the answer depends on is in the key — a second pilot, a second period and a second
  server set each MISS (one shared key hands one pilot's numbers to another);
* the window is the TTL: inside it the answer stands, past it the read runs again;
* a caller's own mutation of what it received never reaches the next caller;
* views arriving together share the build in flight instead of each firing it;
* the cache is bounded, dropping its oldest entry rather than growing with the roster;
* a build that raises is not cached as an answer.

NOTHING HERE RAN AGAINST A REAL DATABASE. The pool is a fake that counts connections (one per
build) and statements; ``_read_progress`` is spied where the reconstruction itself is irrelevant.
"""
from __future__ import annotations

import asyncio
import types

import pytest

from services.webservice import site_reads

SERVERS = ("S1", "S2")


# --------------------------------------------------------------------------- doubles

class _Cursor:
    """A cursor that records the statement and answers it from the pool's table."""

    def __init__(self, pool):
        self._pool = pool
        self._iterator = iter(())

    async def execute(self, statement, params=None):
        self._pool.calls.append((statement, params))
        self._iterator = iter(self._pool.answer(statement, params))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._iterator)
        except StopIteration:
            raise StopAsyncIteration from None


class _Conn:
    def __init__(self, pool):
        self._pool = pool

    def cursor(self, *args, **kwargs):
        return _Cursor(self._pool)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class CountingPool:
    """A pool that counts its connections (one per build) and the statements each one runs.

    Every ``missionstats`` statement answers no rows, so the reconstruction runs over an empty
    stream and the answer is a real (all-zero) payload — enough to count builds and compare them.
    """

    def __init__(self, present: bool = True):
        self.present = present
        self.connections = 0
        self.calls: list[tuple[str, dict]] = []

    def answer(self, statement, params):
        if "to_regclass" in statement:
            return [{"present": self.present}]
        return []

    def connection(self):
        self.connections += 1
        return _Conn(self)

    def statements(self, marker: str) -> int:
        return sum(1 for statement, _ in self.calls if marker in statement)


def _site(key: str = "group1", servers=SERVERS):
    return types.SimpleNamespace(key=key, servers=frozenset(servers))


@pytest.fixture(autouse=True)
def clean_cache():
    """Every test starts and ends with an empty cache — process state with a window."""
    site_reads.forget_progress_reads()
    yield
    site_reads.forget_progress_reads()


# --------------------------------------------------------------------------- the window

@pytest.mark.asyncio
async def test_a_second_view_of_one_pilot_pays_for_the_read_once():
    """Two reads of the same key: ONE build (two statements) and equal answers."""
    pool = CountingPool()
    first = await site_reads.pilot_progress(_site(), pool, "U1", "quarter")
    second = await site_reads.pilot_progress(_site(), pool, "U1", "quarter")

    assert pool.connections == 1, "the second view re-ran the read"
    assert pool.statements("FROM missionstats ms") == 2, (
        "one build is the sortie stream and the kills, not a statement per view")
    assert first == second
    assert first is not None and first["sorties"] == 0


@pytest.mark.asyncio
async def test_a_different_ucid_is_a_different_answer():
    pool = CountingPool()
    await site_reads.pilot_progress(_site(), pool, "U1", "quarter")
    await site_reads.pilot_progress(_site(), pool, "U2", "quarter")
    assert pool.connections == 2, "a second pilot was served the first pilot's entry"


@pytest.mark.asyncio
async def test_a_different_period_is_a_different_answer():
    pool = CountingPool()
    await site_reads.pilot_progress(_site(), pool, "U1", "quarter")
    await site_reads.pilot_progress(_site(), pool, "U1", "year")
    assert pool.connections == 2, "a second period was served the first period's entry"


@pytest.mark.asyncio
async def test_a_different_server_set_is_a_different_answer():
    pool = CountingPool()
    await site_reads.pilot_progress(_site(servers=("S1", "S2")), pool, "U1", "quarter")
    await site_reads.pilot_progress(_site(servers=("S1",)), pool, "U1", "quarter")
    assert pool.connections == 2, (
        "a site covering fewer servers was served the wider site's entry")


@pytest.mark.asyncio
async def test_the_ttl_is_the_window(monkeypatch):
    """Inside the window the answer stands; past it the read runs again."""
    pool = CountingPool()
    await site_reads.pilot_progress(_site(), pool, "U1", "quarter")
    await site_reads.pilot_progress(_site(), pool, "U1", "quarter")
    assert pool.connections == 1, "the answer was re-read inside its window"

    monkeypatch.setattr(site_reads, "PROGRESS_CACHE_TTL", 0.0)
    await site_reads.pilot_progress(_site(), pool, "U1", "quarter")
    assert pool.connections == 2, "a stale entry outlived its TTL"


@pytest.mark.asyncio
async def test_a_caller_that_mutates_its_answer_does_not_change_the_next():
    pool = CountingPool()
    first = await site_reads.pilot_progress(_site(), pool, "U1", "quarter")
    assert isinstance(first, dict)
    first["sorties"] = 999
    first["buckets"].append({"start": "1999-01-04", "sorties": 999})
    first["kd"] = 42.0

    second = await site_reads.pilot_progress(_site(), pool, "U1", "quarter")
    assert isinstance(second, dict)
    assert second["sorties"] == 0, "a caller's mutation reached the cached answer"
    assert second["buckets"] == []
    assert second["kd"] is None


@pytest.mark.asyncio
async def test_two_views_at_once_share_one_build(monkeypatch):
    """A stampede on one pilot awaits the build already in flight instead of firing another."""
    started = asyncio.Event()
    release = asyncio.Event()
    entries = 0

    async def slow_read(site, pool, ucid, period):
        nonlocal entries
        entries += 1
        started.set()
        await release.wait()
        return {"sorties": entries, "buckets": [], "kd": None}

    monkeypatch.setattr(site_reads, "_read_progress", slow_read)
    first = asyncio.ensure_future(site_reads.pilot_progress(_site(), object(), "U1", "quarter"))
    await started.wait()
    second = asyncio.ensure_future(site_reads.pilot_progress(_site(), object(), "U1", "quarter"))
    await asyncio.sleep(0)
    release.set()
    left, right = await asyncio.gather(first, second)

    assert entries == 1, "the waiting view fired its own read"
    assert left == right == {"sorties": 1, "buckets": [], "kd": None}


@pytest.mark.asyncio
async def test_the_cache_is_bounded(monkeypatch):
    """Past the cap the oldest entry is dropped instead of the dict growing with the roster."""
    monkeypatch.setattr(site_reads, "PROGRESS_CACHE_SIZE", 4)

    async def read(site, pool, ucid, period):
        return {"ucid": ucid, "buckets": []}

    monkeypatch.setattr(site_reads, "_read_progress", read)
    for index in range(6):
        await site_reads.pilot_progress(_site(), object(), f"U{index}", "quarter")

    assert len(site_reads._progress_cache) == 4, "the cache grew past its cap"
    kept = {key[1] for key in site_reads._progress_cache}
    assert kept == {"U2", "U3", "U4", "U5"}, f"the oldest entries were not the ones dropped: {kept}"


@pytest.mark.asyncio
async def test_a_failing_build_is_not_cached(monkeypatch):
    """A read that raises answers nothing and leaves the key empty for the next view."""
    answers = []

    async def read(site, pool, ucid, period):
        if not answers:
            answers.append("failed")
            raise RuntimeError("the events table went away")
        answers.append("ok")
        return {"sorties": 1, "buckets": []}

    monkeypatch.setattr(site_reads, "_read_progress", read)
    with pytest.raises(RuntimeError):
        await site_reads.pilot_progress(_site(), object(), "U1", "quarter")

    answered = await site_reads.pilot_progress(_site(), object(), "U1", "quarter")
    assert isinstance(answered, dict)
    assert answered["sorties"] == 1
    assert len(answers) == 2, "the failure was cached as an answer"


@pytest.mark.asyncio
async def test_an_absent_events_table_answers_none_once_and_is_cached():
    """No ``missionstats`` plugin: the probe is an answer, so the page pays for it once."""
    pool = CountingPool(present=False)
    assert await site_reads.pilot_progress(_site(), pool, "U1", "quarter") is None
    assert await site_reads.pilot_progress(_site(), pool, "U1", "quarter") is None
    assert pool.connections == 1, "an absent table was probed on every view"
