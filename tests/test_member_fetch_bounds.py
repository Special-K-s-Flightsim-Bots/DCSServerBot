"""get_members/get_member: one process-wide ceiling, a budget, a timeout and a cache.

The task census named the leak: 10 776 of 10 870 live tasks were the inner ``_get`` of
``get_members`` — one coroutine per unresolved id, each holding a Discord REST call through its
429 retry cycle. The player page is the worst caller: ``_member_names(ctx, [row['discord_id']],
fetch=True)`` asks for ONE id per render, so an id Discord no longer answers for re-opened a fetch
on every render and every one of those tasks stayed alive.

These pins drive the shipped ``DCSServerBot.get_members``/``get_member`` bodies with a fake guild
that counts and times its ``fetch_member`` calls:

* a large request fetches at most ``MEMBER_FETCH_BUDGET`` ids and returns the rest absent;
* the ceiling is process-wide, so two concurrent calls share it;
* a fetch that outlives ``MEMBER_FETCH_TIMEOUT`` resolves to nothing and leaves no task behind;
* a miss and a hit are both cached, and the cache is bounded by ``MEMBER_CACHE_MAX``;
* the truncation warning is rate-limited and carries the requested/accepted counts.
"""
from __future__ import annotations

import asyncio
import time
import types

import pytest

import services.bot.dcsserverbot as bot_module
from services.bot.dcsserverbot import DCSServerBot


class _Log:
    def __init__(self):
        self.warnings: list[str] = []

    def warning(self, message):
        self.warnings.append(message)

    def info(self, message):
        ...

    def error(self, message):
        ...

    def exception(self, message):
        ...

    def debug(self, message):
        ...


class FakeGuild:
    """A guild whose ``fetch_member`` counts calls and the peak number in flight."""

    def __init__(self, cached=(), known=(), delay: float = 0.0, hang: float = 0.0):
        self.cached = {int(i) for i in cached}
        self.known = {int(i) for i in known}
        self.delay = delay
        self.hang = hang
        self.calls: list[int] = []
        self.in_flight = 0
        self.peak = 0

    def get_member(self, user_id):
        return _member(user_id) if int(user_id) in self.cached else None

    async def fetch_member(self, user_id):
        self.calls.append(int(user_id))
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await asyncio.sleep(self.hang or self.delay)
        finally:
            self.in_flight -= 1
        return _member(user_id) if int(user_id) in self.known else None


def _member(user_id):
    return types.SimpleNamespace(id=int(user_id), display_name=f"member-{user_id}")


def _bot(guild: FakeGuild) -> DCSServerBot:
    """A bot without ``__init__`` (that needs a NodeImpl and a live ServiceBus)."""
    bot = DCSServerBot.__new__(DCSServerBot)
    # ``guilds`` is a property over the connection state, so the fake lives there
    bot._connection = types.SimpleNamespace(guilds=[guild], dispatch=lambda *args, **kwargs: None)
    bot.log = _Log()
    bot._member_cache = bot_module.OrderedDict()
    bot._member_snapshots = {}
    bot._track = lambda member: member
    return bot


@pytest.fixture(autouse=True)
def _reset_module_state():
    bot_module._LAST_WARNING.clear()
    bot_module._FETCH_SEMAPHORES.clear()
    yield
    bot_module._LAST_WARNING.clear()
    bot_module._FETCH_SEMAPHORES.clear()


def test_a_large_request_fetches_only_the_budget_and_returns_the_rest_absent():
    guild = FakeGuild(known=range(1, 1001))
    bot = _bot(guild)

    result = asyncio.run(bot.get_members(range(1, 1001)))

    assert len(guild.calls) == bot_module.MEMBER_FETCH_BUDGET == 50
    assert len(result) == 50
    assert set(result) == set(range(1, 51))
    assert not [i for i in range(51, 1001) if i in result]
    # the truncation warning names the caller that asked
    assert len(bot.log.warnings) == 1
    assert 'test_member_fetch_bounds.py:' in bot.log.warnings[0]


def test_an_explicit_budget_sizes_the_window():
    """``budget`` is the caller's window: lower for a render, the whole set for a sync."""
    narrow = _bot(FakeGuild(known=range(1, 1001)))
    assert len(asyncio.run(narrow.get_members(range(1, 1001), budget=10))) == 10

    wide = _bot(FakeGuild(known=range(1, 1001)))
    assert len(asyncio.run(wide.get_members(range(1, 1001), budget=500))) == 500


def test_a_large_explicit_budget_still_respects_the_ceiling():
    """The slotblocking VIP sync asks for every linked id; the fetches stay bounded in flight."""
    guild = FakeGuild(known=range(1, 201), delay=0.001)
    bot = _bot(guild)

    result = asyncio.run(bot.get_members(range(1, 201), budget=200))

    assert len(guild.calls) == 200
    assert len(result) == 200
    assert guild.peak <= bot_module.MEMBER_FETCH_CEILING


def test_the_ceiling_is_process_wide():
    async def run():
        guild = FakeGuild(known=range(1, 61), delay=0.01)
        bot = _bot(guild)
        await asyncio.gather(
            bot.get_members(range(1, 31)),
            bot.get_members(range(31, 61)),
        )
        return guild

    guild = asyncio.run(run())
    assert len(guild.calls) == 60
    assert guild.peak <= bot_module.MEMBER_FETCH_CEILING


def test_a_hanging_fetch_gives_up_and_leaves_no_task_behind(monkeypatch):
    monkeypatch.setattr(bot_module, 'MEMBER_FETCH_TIMEOUT', 0.05)

    async def run():
        guild = FakeGuild(known=range(1, 4), hang=5.0)
        bot = _bot(guild)
        baseline = len(asyncio.all_tasks())
        started = time.monotonic()
        result = await bot.get_members([1, 2, 3])
        elapsed = time.monotonic() - started
        await asyncio.sleep(0)
        return result, elapsed, len(asyncio.all_tasks()) - baseline, bot

    result, elapsed, live_tasks, bot = asyncio.run(run())
    assert result == {}
    assert elapsed < 1.0
    assert live_tasks == 0
    assert any('timed out' in w for w in bot.log.warnings)


def test_the_player_page_miss_is_cached_until_the_miss_ttl(monkeypatch):
    """One id per render with fetch=True — the shape ``_member_names`` asks for."""
    monkeypatch.setattr(bot_module, 'MEMBER_MISS_TTL', 0.05)

    async def run():
        guild = FakeGuild(known=())  # Discord answers 404: the user left the guild
        bot = _bot(guild)
        first = await bot.get_members([1234], fetch=True)
        second = await bot.get_members([1234], fetch=True)
        cached_calls = len(guild.calls)
        await asyncio.sleep(0.1)
        await bot.get_members([1234], fetch=True)
        return first, second, cached_calls, len(guild.calls)

    first, second, cached_calls, after_ttl = asyncio.run(run())
    assert first == {} and second == {}
    assert cached_calls == 1     # the miss was remembered, not re-fetched
    assert after_ttl == 2        # and re-fetched once the window elapsed


def test_a_hit_is_cached_and_the_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(bot_module, 'MEMBER_FETCH_BUDGET', bot_module.MEMBER_CACHE_MAX + 10)

    async def run():
        guild = FakeGuild(known=range(1, 11))
        bot = _bot(guild)
        await bot.get_members(range(1, 11))
        calls = len(guild.calls)
        await bot.get_members(range(1, 11))
        after_second = len(guild.calls)
        # now overflow the cache
        await bot.get_members(range(100, 100 + bot_module.MEMBER_CACHE_MAX + 10))
        return calls, after_second, len(bot._member_cache)

    calls, after_second, size = asyncio.run(run())
    assert calls == 10
    assert after_second == 10            # the hits never reached the REST API
    assert size <= bot_module.MEMBER_CACHE_MAX


def test_get_member_shares_the_same_cache():
    async def run():
        guild = FakeGuild(known=(7,))
        bot = _bot(guild)
        first = await bot.get_member(7)
        second = await bot.get_member(7)
        return first, second, len(guild.calls)

    first, second, calls = asyncio.run(run())
    assert first is not None and second is first
    assert calls == 1


def test_the_truncation_warning_is_rate_limited_and_names_the_counts(monkeypatch):
    guild = FakeGuild(known=range(1, 201))
    bot = _bot(guild)

    asyncio.run(bot.get_members(range(1, 201)))
    asyncio.run(bot.get_members(range(1, 201)))
    assert len(bot.log.warnings) == 1
    warning = bot.log.warnings[0]
    assert 'requested 200' in warning
    assert 'accepted 50' in warning

    bot_module._LAST_WARNING['truncated'] -= bot_module.MEMBER_FETCH_WARN_EVERY + 1
    asyncio.run(bot.get_members(range(1, 201)))
    assert len(bot.log.warnings) == 2
