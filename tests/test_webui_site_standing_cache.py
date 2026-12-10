"""The cached pilot-standing read: one ranking per (database, site, pilot, period, floor) per window.

WHAT THIS SUITE PINS. ``site_reads.pilot_standing`` ranks the site's WHOLE K/D cohort — every pilot
with the flight floor in the period — to read one pilot's place, so it is the expensive half of the
``/me`` page. The cache around it is only correct if:

* two views of one pilot run the ranking ONCE and get equal answers;
* every input the answer depends on is in the key — a second pilot, a second period and a second
  floor each MISS;
* the answer a cached read returns is the SAME answer the uncached read produced: the place, the
  cohort size and all three band cuts, over a seeded cohort with a flight floor that really drops
  pilots;
* an install without the ``missionstats`` table is an answer, cached like any other;
* the window is the TTL.

NOTHING HERE RAN AGAINST A REAL DATABASE. The pool is a fake that answers the standing statement by
ranking a seeded cohort with the statement's own semantics (``ROW_NUMBER`` order, the flight floor,
``CEIL`` band cuts), and counts connections and statements.
"""
from __future__ import annotations

import math
import types

import pytest

from services.webservice import site_reads

SERVERS = ("S1", "S2")

#: The seeded cohort, high K/D first: ``(ucid, K/D, flights in the period)``. ``U-ROOKIE`` flies less
#: than the default floor and ``U-SITTING`` never killed anyone, so neither is ranked — the two
#: ``HAVING`` clauses of the statement are exercised by the fake's ranking.
SEED = (
    ("U2", 4.0, 22),
    ("U3", 3.5, 15),
    ("U4", 3.0, 18),
    ("U5", 2.75, 14),
    ("U1", 2.5, 31),
    ("U6", 2.0, 40),
    ("U7", 1.8, 12),
    ("U8", 1.6, 25),
    ("U9", 1.4, 11),
    ("U10", 1.2, 30),
    ("U11", 1.0, 19),
    ("U12", 0.8, 13),
    ("U-ROOKIE", 9.0, 4),
    ("U-SITTING", 0.0, 30),
)


# --------------------------------------------------------------------------- doubles

class _Cursor:
    """A cursor that records the statement and answers it from the pool's own ranking."""

    def __init__(self, pool):
        self._pool = pool
        self._rows = iter(())

    async def execute(self, statement, params=None):
        self._pool.calls.append((statement, params or {}))
        self._rows = iter(self._pool.answer(statement, params or {}))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._rows)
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


class StandingPool:
    """A pool that ranks :data:`SEED` the way the standing statement does, and counts what ran.

    The ranking is the statement's own semantics: cohort rows are the pilots at or above the bound
    floor with a positive K/D, numbered by ``(value DESC, ucid)`` — ``ROW_NUMBER``, so two equal
    values never share a place — and each band's cut is the value at ``CEIL(size * share)``, with
    ``top10`` at ``LEAST(10, size)``.
    """

    #: What the statement answers for a requested place: a "not ranked" pilot and no cohort at all
    #: both answer ``None`` in the same shape.
    def __init__(self, present: frozenset[str] | set[str] | None = None, seed=SEED):
        self.present = frozenset({"statistics", "missions", "players", "mv_site_pilot_totals",
                                  "mv_site_air_starts", "missionstats"}) \
            if present is None else frozenset(present)
        self.seed = tuple(seed)
        self.connections = 0
        self.calls: list[tuple[str, dict]] = []

    def connection(self):
        self.connections += 1
        return _Conn(self)

    def statements(self, marker: str) -> int:
        return sum(1 for statement, _ in self.calls if marker in statement)

    def answer(self, statement, params):
        if "to_regclass" in statement:
            return [{"present": params.get("name") in self.present}]
        if "ROW_NUMBER() OVER (ORDER BY value DESC, ucid)" not in " ".join(statement.split()):
            return []
        floor = int(params.get("floor") or 0)
        ranked = sorted(((ucid, value, sorties) for ucid, value, sorties in self.seed
                         if sorties >= floor and value > 0),
                        key=lambda pilot: (-pilot[1], pilot[0]))
        if not ranked:
            return [{"size": 0, "place": None, "value": None, "sorties": None,
                     "top10_cut": None, "quarter_cut": None, "half_cut": None}]
        size = len(ranked)
        wanted = params.get("ucid")

        def cut(place: int):
            return ranked[place - 1][1] if 0 < place <= size else None

        mine = next(((place, row) for place, row in enumerate(ranked, start=1)
                     if row[0] == wanted), None)
        return [{
            "size": size,
            "place": mine[0] if mine else None,
            "value": mine[1][1] if mine else None,
            "sorties": mine[1][2] if mine else None,
            "top10_cut": cut(min(10, size)),
            "quarter_cut": cut(math.ceil(size * 0.25)),
            "half_cut": cut(math.ceil(size * 0.50)),
        }]


def _site(key: str = "group1", servers=SERVERS):
    return types.SimpleNamespace(key=key, servers=frozenset(servers))


@pytest.fixture(autouse=True)
def clean_cache():
    """Every test starts and ends with an empty cache — process state with a window."""
    site_reads.forget_standing_reads()
    yield
    site_reads.forget_standing_reads()


# --------------------------------------------------------------------------- pin 1: one read

@pytest.mark.asyncio
async def test_two_views_of_one_pilot_run_the_ranking_once():
    """Two reads of the same key: ONE statement and ONE connection, and equal answers."""
    pool = StandingPool()
    first = await site_reads.pilot_standing(_site(), pool, "U1", "quarter")
    second = await site_reads.pilot_standing(_site(), pool, "U1", "quarter")

    assert pool.connections == 1, "the second view re-ran the cohort ranking"
    assert pool.statements("ROW_NUMBER() OVER (ORDER BY value DESC, ucid)") == 1, (
        "one build is one ranking, not a statement per view")
    assert first == second


@pytest.mark.asyncio
async def test_a_caller_that_mutates_its_answer_does_not_change_the_next():
    pool = StandingPool()
    first = await site_reads.pilot_standing(_site(), pool, "U1", "quarter")
    first["place"] = 999
    first["cuts"]["quarter"] = 42.0

    second = await site_reads.pilot_standing(_site(), pool, "U1", "quarter")
    assert second["place"] == 5, "a caller's mutation reached the cached answer"
    assert second["cuts"]["quarter"] == 3.0


# --------------------------------------------------------------------------- pin 2: the key

@pytest.mark.asyncio
async def test_a_different_pilot_period_or_floor_is_a_different_answer():
    pool = StandingPool()
    await site_reads.pilot_standing(_site(), pool, "U1", "quarter")
    assert pool.connections == 1

    await site_reads.pilot_standing(_site(), pool, "U2", "quarter")
    assert pool.connections == 2, "a second pilot was served the first pilot's entry"

    await site_reads.pilot_standing(_site(), pool, "U1", "year")
    assert pool.connections == 3, "a second period was served the first period's entry"

    raised = await site_reads.pilot_standing(_site(), pool, "U1", "quarter", floor=20)
    assert pool.connections == 4, "a second floor was served the first floor's entry"
    assert raised["floor"] == 20 and (raised["size"], raised["place"]) == (5, 2), raised


# ----------------------------------------------------------------------- pin 3: same answer

@pytest.mark.asyncio
async def test_the_cached_answer_is_the_uncached_answer():
    """The place, the size and all three band cuts against the uncached read's own baseline."""
    pool = StandingPool()
    baseline = await site_reads._read_standing(_site(), pool, "U1", "quarter", site_reads.STANDING_FLOOR)
    first = await site_reads.pilot_standing(_site(), pool, "U1", "quarter")
    second = await site_reads.pilot_standing(_site(), pool, "U1", "quarter")

    assert first == second == baseline, (
        "the cached answer is not the ranking the uncached read produced")
    assert (baseline["size"], baseline["place"], baseline["value"], baseline["sorties"]) \
        == (12, 5, 2.5, 31), baseline
    assert baseline["cuts"] == {"top10": 1.2, "quarter": 3.0, "half": 2.0}, baseline["cuts"]
    assert pool.statements("ROW_NUMBER() OVER (ORDER BY value DESC, ucid)") == 2, (
        "the baseline is one ranking and the two views shared one more")


# --------------------------------------------------------------------------- the window

@pytest.mark.asyncio
async def test_the_ttl_is_the_window(monkeypatch):
    pool = StandingPool()
    await site_reads.pilot_standing(_site(), pool, "U1", "quarter")
    await site_reads.pilot_standing(_site(), pool, "U1", "quarter")
    assert pool.connections == 1, "the answer was re-read inside its window"

    monkeypatch.setattr(site_reads, "STANDING_CACHE_TTL", 0.0)
    await site_reads.pilot_standing(_site(), pool, "U1", "quarter")
    assert pool.connections == 2, "a stale entry outlived its TTL"


@pytest.mark.asyncio
async def test_an_install_without_missionstats_answers_once_and_is_cached():
    """No ``missionstats`` plugin: the probe is an answer, so the page pays for it once."""
    pool = StandingPool(present={"statistics", "missions", "players", "mv_site_pilot_totals"})
    first = await site_reads.pilot_standing(_site(), pool, "U1", "quarter")
    second = await site_reads.pilot_standing(_site(), pool, "U1", "quarter")

    assert first["air_starts"] is False
    assert first == second
    assert pool.connections == 1, "the absent table was probed on every view"


@pytest.mark.asyncio
async def test_the_cache_is_bounded(monkeypatch):
    """Past the cap the oldest entry is dropped instead of the dict growing with the roster."""
    monkeypatch.setattr(site_reads, "STANDING_CACHE_SIZE", 4)
    pool = StandingPool()
    for ucid in ("U1", "U2", "U3", "U4", "U5", "U6"):
        await site_reads.pilot_standing(_site(), pool, ucid, "quarter")

    assert len(site_reads._standing_cache) == 4, "the cache grew past its cap"
    kept = {key[2] for key in site_reads._standing_cache}
    assert kept == {"U3", "U4", "U5", "U6"}, f"the oldest entries were not dropped: {kept}"
