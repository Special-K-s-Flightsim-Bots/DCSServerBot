"""The highscore report reads the pre-aggregated view once per render instead of nine raw scans.

``plugins/userstats/highscore.py`` used to aggregate the raw ``statistics`` table joined to
``missions`` once for playtime and once more for each of the eight panels: nine hash aggregates
over every session row of the server. ``mv_statistics`` already holds those sums per
``(player_ucid, server_name, slot, side, tail_no)``, so one statement answers all eight panels.

The panels are driven here through the real element classes with a fake pool that records every
statement, so what is pinned is the SQL the report actually issues and the ranking it actually
plots — not a re-implementation of either.
"""
from __future__ import annotations

import asyncio
import logging
import re
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from plugins.userstats.filter import MissionIDFilter, PeriodFilter
from plugins.userstats.highscore import (HighscoreElement, HighscorePlaytime, narrows_nothing,
                                         rank)

PANELS = ('Air Targets', 'Ships', 'Air Defence', 'Ground Targets', 'KD-Ratio', 'PvP-KD-Ratio',
          'Most Efficient Killers', 'Most Wasteful Pilots')

SERVER = 'TestServer'


# -------------------------------------------------------------------------------------- fixtures

def _row(discord_id, name, *, server=SERVER, air=0, ships=0, sams=0, ground=0, pvp=0, crashes=0,
         deaths=0, deaths_pvp=0, playtime=0, playtime_over_hour=0):
    """One ``mv_statistics`` row already summed per player, as the statement returns it."""
    return {
        'discord_id': discord_id,
        'name': name,
        'kills_air': air,
        'kills_ships': ships,
        'kills_sams': sams,
        'kills_ground': ground,
        'kills': air + ships + sams + ground,
        'pvp': pvp,
        'crashes': crashes,
        'deaths_total': deaths,
        'deaths_pvp': deaths_pvp,
        'playtime': playtime,
        'kills_over_hour': air + ships + sams + ground,
        'crashes_over_hour': crashes,
        'playtime_over_hour': playtime_over_hour,
        'server_name': server,
    }


#: Five pilots on the server under test and one on another server. Every panel's expected top-3 is
#: written out by hand below, so a change in the arithmetic or the ordering shows up as a diff.
ROWS = [
    _row('1', 'Alice', air=10, sams=2, pvp=6, crashes=1, deaths=4, deaths_pvp=2,
         playtime=7200, playtime_over_hour=7200),
    _row('2', 'Bob', air=6, ships=1, pvp=9, deaths=0, deaths_pvp=0,
         playtime=3600, playtime_over_hour=3600),
    _row('3', 'Carol', ships=5, ground=8, pvp=0, crashes=2, deaths=8, deaths_pvp=0,
         playtime=7200, playtime_over_hour=7200),
    _row('4', 'Dave', deaths=3, deaths_pvp=1, playtime=1800, playtime_over_hour=0),
    _row('5', 'Erin', air=3, ships=3, sams=1, ground=1, pvp=3, crashes=5, deaths=2, deaths_pvp=2,
         playtime=3600, playtime_over_hour=3600),
    _row('6', 'Frank', server='OtherServer', air=50, ships=50, sams=50, ground=50, pvp=100,
         playtime=100000, playtime_over_hour=100000),
]

#: The full ranking each panel must plot, highest first. A pilot with no kills of a panel's type is
#: absent from that panel: Dave is absent everywhere, Alice and Carol from Ships, Bob and Carol
#: from Air Targets, and Bob from Most Wasteful Pilots (no crash per hour of flight).
EXPECTED = {
    'Air Targets': [('Alice', 10), ('Bob', 6), ('Erin', 3)],
    'Ships': [('Carol', 5), ('Erin', 3), ('Bob', 1)],
    'Air Defence': [('Alice', 2), ('Erin', 1)],
    'Ground Targets': [('Carol', 8), ('Erin', 1)],
    'KD-Ratio': [('Bob', 7), ('Erin', Decimal(8) / Decimal(2)), ('Alice', Decimal(12) / Decimal(4)),
                 ('Carol', Decimal(13) / Decimal(8))],
    'PvP-KD-Ratio': [('Bob', 9), ('Alice', Decimal(6) / Decimal(2)), ('Erin', Decimal(3) / Decimal(2))],
    'Most Efficient Killers': [('Erin', Decimal(8) / (Decimal(3600) / 3600)),
                               ('Bob', Decimal(7) / (Decimal(3600) / 3600)),
                               ('Carol', Decimal(13) / (Decimal(7200) / 3600)),
                               ('Alice', Decimal(12) / (Decimal(7200) / 3600))],
    'Most Wasteful Pilots': [('Erin', Decimal(5) / (Decimal(3600) / 3600)),
                             ('Carol', Decimal(2) / (Decimal(7200) / 3600)),
                             ('Alice', Decimal(1) / (Decimal(7200) / 3600))],
}


class Cursor:
    def __init__(self, owner):
        self.owner = owner
        self.sql = ''
        self.rows = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params=None):
        self.sql = ' '.join(sql.split())
        self.owner.executed.append((self.sql, params))
        self.rows = self.owner.answer(self.sql, params)

    async def fetchall(self):
        return self.rows


class Connection:
    def __init__(self, owner):
        self.owner = owner

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def cursor(self, **kwargs):
        return Cursor(self.owner)


class Pool:
    """A pool that records every statement and answers it from the configured row set.

    It emulates the two clauses the statements rely on: the ``server_name`` bind and a trailing
    ``ORDER BY … DESC LIMIT n``.
    """

    def __init__(self, rows):
        self.rows = rows
        self.executed: list[tuple[str, dict | None]] = []

    def connection(self):
        return Connection(self)

    def answer(self, sql, params):
        rows = list(self.rows)
        server_name = (params or {}).get('server_name')
        if server_name:
            rows = [r for r in rows if r['server_name'] == server_name]
        limit = re.search(r'ORDER BY \d+ DESC LIMIT (\d+)$', sql)
        if limit:
            column = 'playtime'
            rows.sort(key=lambda r: r[column], reverse=True)
            rows = rows[:int(limit.group(1))]
        return rows


class Bot:
    def __init__(self):
        self.log = logging.getLogger('test.userstats.highscore')
        self.node = SimpleNamespace()
        self.pool = None
        self.apool = None

    async def get_members(self, discord_ids):
        return {}


class Embed:
    def __init__(self):
        self.title = 'Highscore (TOP 10)'
        self.description = None
        self.footer = SimpleNamespace(text=None)


def build(rows=ROWS):
    pool = Pool(rows)
    bot = Bot()
    bot.apool = pool
    env = SimpleNamespace(bot=bot, embed=Embed(), params={}, figure=None)
    return env, bot, pool


def element(cls, env):
    """A real element without the matplotlib figure: only the axes are a double."""
    el = object.__new__(cls)
    el.env = env
    el.bot = env.bot
    el.apool = env.bot.apool
    el.log = env.bot.log
    el.node = env.bot.node
    el.pool = env.bot.pool
    el.axes = MagicMock()
    return el


def plotted(axes):
    """The ranking the element handed to ``barh``, highest first (it plots lowest first)."""
    labels, values = axes.barh.call_args[0]
    return list(zip(reversed(list(labels)), reversed(list(values))))


async def render_report(env, limit=10, period=None, server_name=SERVER):
    """One report render: the playtime panel and all eight kill-type panels, as the graph does."""
    env.figure = object()  # the graph creates one figure per render
    flt = PeriodFilter(period)
    playtime = element(HighscorePlaytime, env)
    elements = {kill_type: element(HighscoreElement, env) for kill_type in PANELS}
    await asyncio.gather(
        playtime.render(None, server_name, limit, flt),
        *[elements[k].render(None, server_name, limit, k, flt) for k in PANELS],
    )
    return playtime, elements


# ----------------------------------------------------------------------------------------- pins

@pytest.mark.asyncio
async def test_every_statement_reads_the_view_and_never_the_raw_sessions():
    """The point of the change: no ``statistics`` scan and no ``missions`` join for a full period."""
    env, _, pool = build()
    await render_report(env)
    statements = [sql for sql, _ in pool.executed]
    assert statements, 'the render issued no statement'
    for sql in statements:
        assert 'mv_statistics' in sql, sql
        assert 'FROM statistics' not in sql, sql
        assert 'missions' not in sql, sql


@pytest.mark.asyncio
async def test_one_render_issues_two_statements_not_nine():
    """One playtime aggregate plus one aggregate for all eight panels."""
    env, _, pool = build()
    await render_report(env)
    statements = [sql for sql, _ in pool.executed]
    assert len(statements) == 2, statements
    assert sum('kills_air' in sql for sql in statements) == 1, statements


@pytest.mark.asyncio
async def test_every_panel_ranks_from_the_one_shared_result():
    """Eight panels, one fetch: each one derives its own ranking from the same row set."""
    env, bot, pool = build()
    _, elements = await render_report(env)
    assert len(pool.executed) == 2, pool.executed
    rows = pool.answer([sql for sql, _ in pool.executed if 'kills_air' in sql][0],
                       {'server_name': SERVER})
    for kill_type in PANELS:
        assert [r['name'] for r in rank(rows, kill_type, 10)] == \
               [name for name, _ in EXPECTED[kill_type]], kill_type
        assert plotted(elements[kill_type].axes) == EXPECTED[kill_type], kill_type


@pytest.mark.asyncio
@pytest.mark.parametrize('kill_type', PANELS)
async def test_each_panel_plots_its_hand_written_top_three(kill_type):
    env, _, _ = build()
    _, elements = await render_report(env, limit=3)
    assert plotted(elements[kill_type].axes) == EXPECTED[kill_type][:3]


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [1, 2, 3])
async def test_the_limit_truncates_every_panel(limit):
    env, _, _ = build()
    playtime, elements = await render_report(env, limit=limit)
    for kill_type in PANELS:
        assert plotted(elements[kill_type].axes) == EXPECTED[kill_type][:limit], kill_type
    assert len(playtime.axes.barh.call_args[0][0]) == min(limit, len(ROWS) - 1)


@pytest.mark.asyncio
async def test_the_playtime_panel_keeps_its_own_statement_and_ordering():
    """The playtime statement keeps the trailing ``LIMIT``; the panel statement carries none."""
    env, _, pool = build()
    playtime, _ = await render_report(env, limit=10)
    statements = [sql for sql, _ in pool.executed]
    playtime_sql = [sql for sql in statements if 'kills_air' not in sql]
    assert len(playtime_sql) == 1, statements
    assert re.search(r'ORDER BY 3 DESC LIMIT 10$', playtime_sql[0]), playtime_sql[0]
    assert 'kills_air' in [sql for sql in statements if 'kills_air' in sql][0]
    assert not re.search(r'LIMIT \d+$', [sql for sql in statements if 'kills_air' in sql][0]), \
        'the shared panel statement must not truncate before the panels rank'
    # 5 pilots on the server, plotted lowest first, so the top bar is the last value
    assert playtime.axes.barh.call_args[0][1] == [0.5, 1.0, 1.0, 2.0, 2.0]


@pytest.mark.asyncio
async def test_a_later_render_of_the_same_report_fetches_again():
    """The share is one render wide: paginating back to a server must not serve cached rows."""
    env, _, pool = build()
    await render_report(env)
    assert len(pool.executed) == 2, pool.executed
    await render_report(env)
    assert len(pool.executed) == 4, pool.executed


@pytest.mark.asyncio
async def test_a_player_of_another_server_never_ranks():
    """Frank outranks everybody on every panel and must still be absent: the server filter holds."""
    env, _, pool = build()
    _, elements = await render_report(env)
    for kill_type in PANELS:
        names = [name for name, _ in plotted(elements[kill_type].axes)]
        assert 'Frank' not in names, kill_type
        assert names == [name for name, _ in EXPECTED[kill_type]], kill_type
    assert all('%(server_name)s' in sql for sql, _ in pool.executed), pool.executed


@pytest.mark.asyncio
async def test_a_period_filter_still_reads_the_raw_sessions():
    """``mv_statistics`` has no ``hop_on``/``hop_off`` and no mission, so a period must not use it."""
    env, _, pool = build()
    await render_report(env, period='week')
    statements = [sql for sql, _ in pool.executed]
    assert len(statements) == 2, statements
    for sql in statements:
        assert 'FROM statistics' not in sql, sql
        assert 'statistics s' in sql and 'missions m' in sql, sql
        assert 'mv_statistics' not in sql, sql
        assert "s.hop_on > ((now() AT TIME ZONE 'utc') - interval '1 week')" in sql, sql


@pytest.mark.parametrize('period, expected', [
    (None, True),
    ('all', True),
    ('week', False),
    ('today', False),
    ('month', False),
    ('20240101-20240201', False),
])
def test_only_an_unfiltered_period_can_read_the_view(period, expected):
    bot = SimpleNamespace(servers={}, node=SimpleNamespace())
    assert narrows_nothing(PeriodFilter(period).filter(bot)) is expected


def test_a_mission_filter_cannot_be_expressed_against_the_view():
    """The mission predicates name ``m.*``; the view has no such column, so the raw path stays."""
    assert narrows_nothing(MissionIDFilter('mission_id:42').filter(None)) is False
