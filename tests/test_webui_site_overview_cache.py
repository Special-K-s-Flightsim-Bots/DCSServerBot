"""The overview's reads run concurrently and answer from a bounded, per-read window cache.

WHAT THIS SUITE PINS
--------------------
* P1 — ONE cold render: the seven reads that stand alone (or take the air-start series) run
  TOGETHER, so the peak of statements in flight goes from ``1`` — the serial order the page used —
  to ``7``, while the number of statements ISSUED for that render is unchanged;
* P2 — a section that is switched off still costs ZERO statements for its read, and the payload
  carries that read's empty answer;
* P3 — a cached render answers the payload the uncached reads produce for the same seeded data, and
  issues no statement at all;
* P4 — the live half of the fleet board is NOT cached: a changed roster states different
  ``players_online`` on two renders while the historical statement ran once;
* P5 — the window is PER READ: a short one re-reads while a long one still answers from the cache;
* P6 — every input an answer depends on is in the key (a second pool, a second site scope and a
  second read argument each MISS), the cache is bounded, and a caller gets its own copy.

NOTHING HERE RAN AGAINST A REAL DATABASE. The pool is a fake that answers each read's own statement
by marker, counts the statements it is given and records how many were in flight at once; the
``site_overview.read`` payload is compared read for read, never rendered.
"""
from __future__ import annotations

import asyncio
import types

import pytest

from services.webservice import site_reads
from services.webservice.pages import site_overview

SERVERS = ("Root-1", "Root-2")
SECTIONS = site_overview.SECTION_IDS

#: The sentinels every read answers, in a range no other figure uses.
FIGURES = {"known": 1111, "playtime": 111 * 3600, "sessions": 17, "avg": 3600, "sorties": 4343,
           "missions": 9, "active": 5, "air_starts": 13, "aircraft": "Sentinel Jet", "usage": 47,
           "hours": 13, "pilot": "Sentinel Pilot"}

#: The statement marker of each read, so "this read ran" is read off the statement it would run.
READ_STATEMENTS = {
    "sortie_air_starts": "AS air_starts",
    "community_totals": "AS known_pilots",
    "activity_over_time": "TO_CHAR(week_start",
    "board_figures": "FROM mv_serverstats",
    "leaderboard": "FROM mv_site_pilot_totals",
    "squadrons": "WITH site_players AS",
    "top_aircraft": "FROM mv_site_aircraft",
    "hours_of_day": "FROM mv_site_hours",
}

#: The reads the overview caches, and so the reads :data:`site_reads.OVERVIEW_TTLS` must state.
CACHED_READS = frozenset(READ_STATEMENTS)


# --------------------------------------------------------------------------- doubles

class _Cursor:
    def __init__(self, pool):
        self._pool = pool
        self._rows = iter(())

    async def execute(self, statement, params=None):
        self._rows = iter(await self._pool.run(statement, params or {}))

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


class _Connection:
    def __init__(self, pool):
        self._pool = pool

    def cursor(self, **_kwargs):
        return _Cursor(self._pool)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class StubPool:
    """A pool that answers the reads by statement marker and instruments what it was given.

    ``run`` is the instrument: it records the statement, holds it IN FLIGHT for one event-loop turn
    — so a second read started at the same moment is observed beside it — then answers it. The
    peak of ``in_flight`` is what a serial render and a concurrent one differ by.
    """

    def __init__(self, figures=None):
        self.calls: list[tuple[str, dict]] = []
        self.figures = dict(figures or FIGURES)
        self.connections = 0
        self.in_flight = 0
        self.peak = 0

    def connection(self):
        self.connections += 1
        return _Connection(self)

    async def run(self, statement, params):
        self.calls.append((statement, params))
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await asyncio.sleep(0)
            return self.answer(statement, params)
        finally:
            self.in_flight -= 1

    def ran(self, read: str) -> bool:
        """Whether the statement of *read* was run at all."""
        return any(READ_STATEMENTS[read] in statement for statement, _params in self.calls)

    def count(self, marker: str) -> int:
        return sum(1 for statement, _params in self.calls if marker in statement)

    def answer(self, statement, params):
        figures = self.figures
        names = list(params.get("servers") or ())
        if "to_regclass" in statement:
            return [{"present": True}]
        if "FROM mv_site_air_starts" in statement and "AS air_starts" in statement:
            return [{"week": "2026-W44", "air_starts": figures["air_starts"]}]
        if "AS known_pilots" in statement:
            return [{"known_pilots": figures["known"], "total_playtime": figures["playtime"],
                     "sessions": figures["sessions"], "avg_session": figures["avg"],
                     "sorties": figures["sorties"], "missions_flown": figures["missions"],
                     "active_this_week": figures["active"],
                     "active_last_week": figures["active"] - 2}]
        if "TO_CHAR(week_start" in statement:
            return [{"week": "2026-W44", "playtime": figures["playtime"], "pilots": 3,
                     "sorties": figures["sorties"]}]
        if "FROM mv_serverstats" in statement:
            return [{"server_name": names[0], "playtime": figures["playtime"],
                     "sessions": figures["sessions"]}]
        if "FROM mv_site_pilot_totals" in statement:
            return [{"ucid": "u-1", "name": figures["pilot"], "value": figures["playtime"]}]
        if "FROM mv_site_aircraft" in statement:
            return [{"slot": figures["aircraft"], "playtime": figures["playtime"]}]
        if "FROM mv_statistics" in statement:
            return [{"slot": figures["aircraft"], "sessions": figures["usage"]}]
        if "FROM mv_site_hours" in statement:
            key, bucket = ("hour", 20) if "GROUP BY hour" in statement else ("dow", 6)
            return [{key: bucket, "seconds": figures["hours"] * 3600,
                     "sessions": figures["sessions"]}]
        return []


def site(names=SERVERS):
    """A resolved site context: every read's scope guard requires its server set."""
    return types.SimpleNamespace(key="root", name="Root", servers=frozenset(names))


def roster(*players) -> dict:
    """One live server object per entry in *players*: a running server with that many pilots."""
    return {"Root-1": types.SimpleNamespace(
        name="Root-1", status="running",
        players={name: types.SimpleNamespace(active=True) for name in players})}


async def _serial_render(site_ctx, pool, sections=None):
    """The pre-change order: every read awaited one after another, the page's own sequence.

    The ``_read_*`` bodies are called, so this baseline is the reads themselves with no cache in
    front of them — which is what the statement count of one cold render is measured against.
    """
    enabled = set(SECTIONS if sections is None else sections)
    starts = await site_reads._read_sortie_air_starts(site_ctx, pool)
    totals = await site_reads._read_community_totals(site_ctx, pool, air_starts=starts)
    activity = (await site_reads._read_activity_over_time(site_ctx, pool,
                                                          site_reads.DEFAULT_ACTIVITY_WINDOW,
                                                          air_starts=starts)
                if "season" in enabled else {})
    board = await site_reads.server_board(site_ctx, pool)
    pilots = (await site_reads._read_leaderboard(site_ctx, pool, metric="playtime", period="all",
                                                 air_starts=False)
              if "standings" in enabled else {})
    squadrons = await site_reads._read_squadrons(site_ctx, pool) if "squadrons" in enabled else []
    aircraft = await site_reads._read_top_aircraft(site_ctx, pool) if "aircraft" in enabled else {}
    hours = await site_reads._read_hours_of_day(site_ctx, pool) if "when_we_fly" in enabled else {}
    return {"totals": totals, "activity": activity, "board": board, "pilots": pilots,
            "squadrons": squadrons, "aircraft": aircraft, "hours_of_day": hours}


# ------------------------------------------------------------- P1: one render, concurrently

def test_the_seven_reads_of_one_render_run_together():
    """The peak of statements in flight is 1 in the serial order and 7 in one render's gather."""
    serial_pool, pool = StubPool(), StubPool()
    asyncio.run(_serial_render(site(), serial_pool))
    payload = asyncio.run(site_overview.read(site(), pool, SECTIONS))

    assert payload["totals"] and payload["board"] and payload["activity"]
    # THE COUNT DOES NOT DROP — a render issues the same statements either way; what changes is
    # how many of them are in flight at once, which is the wall clock of one view.
    assert len(pool.calls) == len(serial_pool.calls), (len(serial_pool.calls), len(pool.calls))
    assert serial_pool.peak == 1, f"the serial order held {serial_pool.peak} statements in flight"
    assert pool.peak == 7, f"one render held {pool.peak} statements in flight, not 7"

    # the air-start series is the ONE real dependency: it is read before the gather, so its
    # statement is never in flight beside the reads that consume its answer
    first = serial_pool.calls[0][0]
    assert "AS air_starts" in first or "to_regclass" in first


# --------------------------------------------------- P2: a switched-off section costs nothing

def test_a_switched_off_section_costs_no_statement():
    pool = StubPool()
    payload = asyncio.run(site_overview.read(site(), pool, ["community", "season", "aircraft"]))

    for off in ("leaderboard", "squadrons", "hours_of_day"):
        assert not pool.ran(off), f"'{off}' ran for a section that is off"
    assert payload["pilots"] == {} and payload["squadrons"] == [] and payload["hours_of_day"] == {}
    # … and the reads that ARE on ran, so the assertions above are about the switch
    for on in ("sortie_air_starts", "community_totals", "activity_over_time", "board_figures",
               "top_aircraft"):
        assert pool.ran(on), f"'{on}' did not run on a site that shows it"


# ------------------------------------------ P3: the cached render answers the uncached payload

def test_a_cached_render_answers_what_the_uncached_reads_produce():
    ctx, pool = site(), StubPool()
    expected = asyncio.run(_serial_render(ctx, StubPool()))
    first = asyncio.run(site_overview.read(ctx, pool, SECTIONS))
    issued = len(pool.calls)
    second = asyncio.run(site_overview.read(ctx, pool, SECTIONS))

    assert first == expected, "the read pipeline and the page disagree about one render's answer"
    assert second == first, "the cached render answered something else"
    assert len(pool.calls) == issued, \
        f"the cached render issued {len(pool.calls) - issued} statement(s)"


# ------------------------------------- P4: the live band's own figures are never cached

def test_the_live_half_of_the_board_is_not_cached():
    pool = StubPool()
    first = asyncio.run(site_reads.server_board(site(), pool, roster("p1")))
    second = asyncio.run(site_reads.server_board(site(), pool, roster("p1", "p2")))

    assert first[0]["players_online"] == 1
    assert second[0]["players_online"] == 2, "the live figure came from the cache"
    assert pool.count("FROM mv_serverstats") == 1, "the historical half was read twice"


# ------------------------------------------------------ P5: the window is chosen per read

def test_the_window_is_per_read(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(site_reads, "_overview_clock", lambda: clock[0])
    ctx, pool = site(), StubPool()
    asyncio.run(site_overview.read(ctx, pool, SECTIONS))
    issued = len(pool.calls)

    clock[0] += 61.0
    asyncio.run(site_overview.read(ctx, pool, SECTIONS))
    second = [statement for statement, _params in pool.calls[issued:]]
    assert any("AS known_pilots" in statement for statement in second), \
        "community_totals' minute had expired and did not re-read"
    assert not any("FROM mv_site_hours" in statement for statement in second), \
        "the five-minute read re-ran inside its window"

    issued = len(pool.calls)
    clock[0] += 300.0
    asyncio.run(site_overview.read(ctx, pool, SECTIONS))
    third = [statement for statement, _params in pool.calls[issued:]]
    assert any("FROM mv_site_hours" in statement for statement in third), \
        "the five-minute read did not re-read once its window was over"


def test_the_window_table_states_every_cached_read():
    assert set(site_reads.OVERVIEW_TTLS) == CACHED_READS
    assert all(window > 0 for window in site_reads.OVERVIEW_TTLS.values())
    # the live band's historical half cannot stand longer than the rest of the board
    assert site_reads.OVERVIEW_TTLS["board_figures"] <= 60.0


# --------------------------------------------- P6: the key covers the inputs, and the bound

def test_every_input_an_answer_depends_on_is_in_the_key():
    ctx, pool = site(), StubPool()
    asyncio.run(site_reads.top_aircraft(ctx, pool))
    issued = len(pool.calls)
    asyncio.run(site_reads.top_aircraft(ctx, pool))
    assert len(pool.calls) == issued, "the same key missed its own entry"

    asyncio.run(site_reads.top_aircraft(ctx, pool, limit=2))
    assert len(pool.calls) > issued, "a second row limit shared the first one's entry"

    other_pool = StubPool()
    asyncio.run(site_reads.top_aircraft(ctx, other_pool))
    assert other_pool.calls, "a second database shared the first one's entry"

    scoped = StubPool()
    asyncio.run(site_reads.top_aircraft(site(("Root-1",)), scoped))
    assert scoped.calls, "a second server scope shared the first site's entry"


def test_the_cache_is_bounded():
    site_reads.forget_overview_reads()
    pool = StubPool()
    for index in range(site_reads.OVERVIEW_CACHE_SIZE + 17):
        site_reads._remember_overview(("top_aircraft", "root", SERVERS, index, id(pool)),
                                      float(index), 60.0, pool, {})
    assert len(site_reads._overview_cache) == site_reads.OVERVIEW_CACHE_SIZE


def test_a_caller_gets_its_own_copy():
    ctx, pool = site(), StubPool()
    first = asyncio.run(site_reads.top_aircraft(ctx, pool))
    first["rows"].append({"slot": "Tampered", "playtime": 0, "sessions": 0})
    second = asyncio.run(site_reads.top_aircraft(ctx, pool))
    assert all(row["slot"] != "Tampered" for row in second["rows"]), \
        "mutating one caller's answer changed the next caller's"


@pytest.mark.parametrize("read", sorted(CACHED_READS))
def test_every_cached_read_answers_from_the_cache_on_the_second_call(read):
    """Each read, on its own: one build, then the same answer with no statement."""
    ctx, pool = site(), StubPool()
    callers = {
        "sortie_air_starts": lambda: site_reads.sortie_air_starts(ctx, pool),
        "community_totals": lambda: site_reads.community_totals(ctx, pool, air_starts={}),
        "activity_over_time": lambda: site_reads.activity_over_time(ctx, pool),
        "board_figures": lambda: site_reads._board_figures(ctx, pool),
        "leaderboard": lambda: site_reads.leaderboard(ctx, pool, air_starts=False),
        "squadrons": lambda: site_reads.squadrons(ctx, pool),
        "top_aircraft": lambda: site_reads.top_aircraft(ctx, pool),
        "hours_of_day": lambda: site_reads.hours_of_day(ctx, pool),
    }
    first = asyncio.run(callers[read]())
    issued = len(pool.calls)
    second = asyncio.run(callers[read]())
    assert second == first
    assert len(pool.calls) == issued, f"'{read}' re-read an answer that was still inside its window"
