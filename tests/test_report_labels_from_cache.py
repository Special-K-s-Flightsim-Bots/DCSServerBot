"""Chart labels come from the guild member cache, never from a REST fetch.

WHAT THIS SUITE PINS
--------------------
The label lookup of ``HighscoreTraps`` (greenieboard), ``HighscoreTrueSkill`` (competitive) and
``HighscoreCredits`` (creditsystem) is one ``bot.get_members`` call with ``fetch=False``:

* the call asks for every row's id except the unlinked ``'-1'``, and asks once;
* a row whose member is not cached keeps the name the row stored, and no fetch is issued for it;
* a cached member still supplies its ``display_name``.

The stub bot counts a fetch instead of performing one, so a call site that leaves ``fetch`` at its
default fails the fetch-count pin before any network is involved. The element bodies are the
shipped ones; only the pool, the bot and the filter are doubles.
"""
from __future__ import annotations

import logging
import types
from typing import Any, cast

import discord
import matplotlib
import pytest

matplotlib.use('Agg')
from matplotlib import pyplot as plt  # noqa: E402

from core.report.env import ReportEnv  # noqa: E402

LOGGER_NAME = 'report-label-test'

CACHED = 110000000000000001
GONE = 110000000000000002
UNLINKED = '-1'

#: rows in the shape the three statements return them: ``discord_id`` is a string.
ROWS = [
    {'discord_id': str(CACHED), 'name': 'StoredCached', 'value': 10},
    {'discord_id': str(GONE), 'name': 'StoredGone', 'value': 5},
    {'discord_id': UNLINKED, 'name': 'StoredUnlinked', 'value': 1},
]


class _Cursor:
    def __init__(self, rows: list[dict]):
        self._rows = rows
        self.sql = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params=None):
        self.sql = sql

    async def fetchall(self) -> list[dict]:
        return self._rows


class _Conn:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    def cursor(self, row_factory=None) -> _Cursor:
        return _Cursor(self._rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Pool:
    """An ``apool`` double whose statements answer the fixed rows."""

    def __init__(self, rows: list[dict]):
        self._rows = rows

    def connection(self) -> _Conn:
        return _Conn(self._rows)


class _Member:
    def __init__(self, display_name: str):
        self.display_name = display_name


class _Bot:
    """The members of ``DCSServerBot`` a report element touches, with a fetch counter."""

    def __init__(self, rows: list[dict], cache: dict[int, _Member]):
        self.log = logging.getLogger(LOGGER_NAME)
        self.pool = None
        self.apool = _Pool(rows)
        self.node = types.SimpleNamespace(name='Node-1')
        self.version = '1'
        self.sub_version = '0'
        self.cache = cache
        self.calls: list[tuple[list[int], bool]] = []
        self.fetches = 0

    async def get_members(self, user_ids, fetch: bool = True, concurrency: int = 5,
                          budget: int | None = None) -> dict[int, _Member]:
        ids = [int(user_id) for user_id in user_ids]
        self.calls.append((ids, fetch))
        if fetch:
            self.fetches += 1
        return {user_id: self.cache[user_id] for user_id in ids if user_id in self.cache}


class _Filter:
    """The two members of a ``StatisticsFilter`` the trap highscore reads."""

    def format(self, bot) -> str:
        return ''

    def filter(self, bot) -> str:
        return 'TRUE'


def _element(cls: type, rows: list[dict] = ROWS,
             cache: dict[int, _Member] | None = None) -> tuple[_Bot, Any]:
    bot = _Bot(rows, {CACHED: _Member('DisplayCached')} if cache is None else cache)
    env = ReportEnv(cast(Any, bot))
    env.embed = discord.Embed(title='labels')
    env.figure = plt.figure(figsize=(4, 4))
    return bot, cls(env, 1, 1)


def _labels(axes) -> list[str]:
    return [tick.get_text() for tick in axes.get_yticklabels()]


def _assert_cache_only(bot: _Bot, axes) -> None:
    assert bot.calls == [([CACHED, GONE], False)], f"the lookup was not a single cache read: {bot.calls}"
    assert bot.fetches == 0, "a member was fetched over REST"
    # the labels are inserted at the front of the list, so the rows arrive reversed
    assert _labels(axes) == ['StoredUnlinked', 'StoredGone', 'DisplayCached'], _labels(axes)


@pytest.fixture(autouse=True)
def _close_figures():
    yield
    plt.close('all')


@pytest.mark.asyncio
async def test_greenieboard_trap_highscore_labels_from_the_cache_only():
    from plugins.greenieboard.reports import HighscoreTraps

    bot, element = _element(HighscoreTraps)
    await element.render(None, None, 10, _Filter(), bar_labels=False)
    _assert_cache_only(bot, element.axes)


@pytest.mark.asyncio
async def test_competitive_trueskill_highscore_labels_from_the_cache_only():
    from plugins.competitive.reports import HighscoreTrueSkill

    bot, element = _element(HighscoreTrueSkill)
    await element.render(None, 10, _Filter(), bar_labels=False)
    _assert_cache_only(bot, element.axes)


@pytest.mark.asyncio
async def test_creditsystem_highscore_labels_from_the_cache_only():
    from plugins.creditsystem.highscore import HighscoreCredits

    bot, element = _element(HighscoreCredits)
    await element.render(None, None, 10, bar_labels=False)
    _assert_cache_only(bot, element.axes)


@pytest.mark.asyncio
async def test_an_empty_row_set_asks_nothing():
    from plugins.creditsystem.highscore import HighscoreCredits

    bot, element = _element(HighscoreCredits, rows=[])
    await element.render(None, None, 10, bar_labels=False)
    assert bot.calls == [([], False)], bot.calls
    assert _labels(element.axes) == []


def _call_text(source: str) -> str:
    """The first ``get_members(...)`` call in *source*, argument list included."""
    start = source.index('get_members(') + len('get_members(')
    depth = 1
    for index in range(start, len(source)):
        if source[index] == '(':
            depth += 1
        elif source[index] == ')':
            depth -= 1
            if depth == 0:
                return source[start:index]
    raise AssertionError('unbalanced get_members call')


def test_the_three_call_sites_pass_fetch_false():
    """The shipped source, so a call site added later cannot quietly fetch again."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for path in ('plugins/greenieboard/reports.py', 'plugins/competitive/reports.py',
                 'plugins/creditsystem/highscore.py'):
        call = _call_text((root / path).read_text(encoding='utf-8'))
        assert 'fetch=False' in call, f'{path}: get_members({call})'
