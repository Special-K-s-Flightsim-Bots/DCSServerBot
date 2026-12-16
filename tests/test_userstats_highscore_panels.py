"""The highscore report ranks in Postgres: one pilot CTE, nine LIMITed branches.

``plugins/userstats/highscore.py`` builds every pilot of the server once into a MATERIALIZED CTE and
then ranks each of the nine panels from that CTE, so one render issues exactly one statement
returning at most ``len(PANELS) * limit`` rows, already in each panel's order. A pilot is one
account; accounts the database links to one Discord id are that one pilot. Python groups those rows
by their ``panel`` column and plots them as they arrived; it neither ranks nor truncates. The
playtime panel is the ninth branch and reads the same result, so it costs no scan of its own.

The panels are driven here through the real element classes with a fake pool that records every
statement and emulates the statement's branches, so what is pinned is the SQL the report actually
issues and the order it actually plots — not a re-implementation of either. The pins that need
PostgreSQL itself (the two halves unioning, the group key being legal, two accounts staying two
rows) run against ``DCSSB_TEST_PG_URL`` in a throwaway schema, and skip when it is unset.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from core.report.base import Report
from core.report.elements import (add_report_plot_ms, report_member_lookup, report_members_ms,
                                  report_plot_ms, reset_report_timing)
from core.report.env import ReportEnv
from plugins.userstats import highscore
from plugins.userstats.filter import MissionIDFilter, PeriodFilter
from plugins.userstats.highscore import (PANELS, PANEL_WORK_MEM, HighscoreElement, HighscorePanelBase,
                                         HighscorePlaytime, _panel_branches, _pilot_rows,
                                         _row_columns, _source, fetch_panel_rows, narrows_nothing,
                                         panel_rows)

SERVER = 'TestServer'

#: The eight kill-type panels, which are one ``HighscoreElement`` each in the report JSON.
KILL_PANELS = tuple(panel for panel in PANELS if panel != 'Playtime')

#: The view a filter that narrows nothing reads, and the raw relations a filter that narrows reads.
VIEW_SOURCE = 'mv_site_pilot_totals s JOIN players p ON p.ucid = s.player_ucid'
RAW_SOURCE = 'players p, statistics s, missions m'


# -------------------------------------------------------------------------------------- fixtures

def _row(discord_id, name, *, server=SERVER, air=0, ships=0, sams=0, ground=0, pvp=0, crashes=0,
         deaths=0, deaths_pvp=0, playtime=0, playtime_over_hour=0):
    """One aggregate row already summed per player, as the CTE aggregates it."""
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
#: absent from that panel: Dave is absent everywhere but Playtime, Alice and Carol from Ships, Bob
#: and Carol from Air Targets, and Bob from Most Wasteful Pilots (no crash per hour of flight).
#: Ties are broken by name, which is the statement's own second sort key.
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
    'Playtime': [('Alice', 7200), ('Carol', 7200), ('Bob', 3600), ('Erin', 3600), ('Dave', 1800)],
}

#: Enough pilots that every panel has more candidates than the limits pinned here.
MANY = [
    _row(str(i), f'Pilot{i:02d}', air=60 - i, ships=i % 7, sams=i % 5, ground=i % 3, pvp=i % 11,
         crashes=i % 4, deaths=i % 5, deaths_pvp=i % 3, playtime=3600 * (1 + i % 4),
         playtime_over_hour=3600 * (1 + i % 4))
    for i in range(1, 61)
] + [_row('99', 'Outsider', server='OtherServer', air=500, ships=500, sams=500, ground=500,
          pvp=500, crashes=500, deaths=1, deaths_pvp=1, playtime=100000,
          playtime_over_hour=100000)]


#: The value each branch ranks, mirrored on the fixture rows so that the double can answer the
#: statement it cannot execute. The SQL in ``highscore.py`` is the source of truth.
def _value(panel, row):
    if panel == 'Air Targets':
        return row['kills_air']
    if panel == 'Ships':
        return row['kills_ships']
    if panel == 'Air Defence':
        return row['kills_sams']
    if panel == 'Ground Targets':
        return row['kills_ground']
    if panel == 'KD-Ratio':
        deaths = row['deaths_total'] or 0
        return Decimal(row['kills']) if deaths == 0 else Decimal(row['kills']) / Decimal(deaths)
    if panel == 'PvP-KD-Ratio':
        deaths = row['deaths_pvp'] or 0
        return Decimal(row['pvp']) if deaths == 0 else Decimal(row['pvp']) / Decimal(deaths)
    if panel == 'Most Efficient Killers':
        return Decimal(row['kills_over_hour']) / (Decimal(row['playtime_over_hour']) / 3600)
    if panel == 'Most Wasteful Pilots':
        return Decimal(row['crashes_over_hour']) / (Decimal(row['playtime_over_hour']) / 3600)
    if panel == 'Playtime':
        return row['playtime']
    raise KeyError(panel)


def _gate(panel, row):
    """The ``WHERE`` a branch carries: a zero metric keeps the player out of that panel."""
    if panel == 'Most Efficient Killers':
        return row['kills_over_hour'] > 0 and row['playtime_over_hour'] > 0
    if panel == 'Most Wasteful Pilots':
        return row['crashes_over_hour'] > 0 and row['playtime_over_hour'] > 0
    return _value(panel, row) > 0


#: The server default the fake connection reports for ``work_mem`` outside a transaction.
DEFAULT_WORK_MEM = '4MB'


class Result:
    """The one-row result a ``SHOW`` statement returns."""

    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.sql = ''
        self.rows = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params=None):
        self.sql = ' '.join(sql.split())
        self.conn.owner.executed.append((self.sql, params))
        #: the ``work_mem`` in force while the statement itself ran
        self.conn.owner.work_mem_seen.append(self.conn.work_mem)
        self.conn.owner.events.append('statement')
        self.rows = self.conn.owner.answer(self.sql, params)

    async def fetchall(self):
        return self.rows


class Transaction:
    """A transaction that records being opened and closed, and reverts the connection's ``SET LOCAL``."""

    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        self.conn.owner.events.append('begin')
        self.conn.open += 1
        return self

    async def __aexit__(self, *exc):
        self.conn.open -= 1
        # ``SET LOCAL`` is transactional: the setting dies with the transaction
        self.conn.work_mem = self.conn.default_work_mem
        self.conn.owner.events.append('rollback' if exc[0] else 'commit')
        return False


class Connection:
    """A connection on which ``SET LOCAL`` holds only while a transaction is open.

    ``work_mem`` is a per-connection setting; the fake keeps the server's default beside it and
    restores the default when a transaction closes, which is what ``SET LOCAL`` guarantees.
    """

    def __init__(self, owner):
        self.owner = owner
        self.default_work_mem = DEFAULT_WORK_MEM
        self.work_mem = DEFAULT_WORK_MEM
        self.open = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def transaction(self):
        return Transaction(self)

    def cursor(self, **kwargs):
        return Cursor(self)

    async def execute(self, sql, params=None):
        text = ' '.join(sql.split())
        head = text.upper()
        if head.startswith('SET LOCAL WORK_MEM'):
            self.owner.events.append('set-local')
            self.owner.settings.append(text)
            self.work_mem = text.split("'")[1]
            return Result(None)
        if head.startswith('SHOW WORK_MEM'):
            return Result((self.work_mem,))
        raise AssertionError(f'unexpected statement: {text}')


class Pool:
    """A pool that records every statement and answers it from the configured row set.

    It emulates the clauses the panel statement relies on: the ``server_name`` bind, the per-branch
    ``WHERE`` gate and ``ORDER BY value DESC, name LIMIT n``. Any other statement is an error: the
    report is pinned to issuing the one aggregate.

    Beside the statements it keeps the session-level trail: ``settings`` (the ``SET LOCAL``
    statements), ``events`` (transaction opened, setting applied, statement run, transaction closed)
    and ``work_mem_seen`` (the setting in force while each statement ran).
    """

    def __init__(self, rows):
        self.rows = rows
        self.executed: list[tuple[str, dict | None]] = []
        self.settings: list[str] = []
        self.events: list[str] = []
        self.work_mem_seen: list[str] = []
        self.connections: list[Connection] = []

    def connection(self):
        conn = Connection(self)
        self.connections.append(conn)
        return conn

    def answer(self, sql, params):
        assert 'WITH pilots AS MATERIALIZED' in sql, sql
        rows = list(self.rows)
        server_name = (params or {}).get('server_name')
        if server_name:
            rows = [r for r in rows if r['server_name'] == server_name]
        return self.panels(sql, rows, params['limit'])

    @staticmethod
    def panels(sql, rows, limit):
        out = []
        for panel in PANELS:
            if f"'{panel}' AS panel" not in sql:
                continue
            branch = [r for r in rows if _gate(panel, r)]
            branch.sort(key=lambda r: r['name'])
            branch.sort(key=lambda r: _value(panel, r), reverse=True)
            out.extend({'panel': panel, 'discord_id': r['discord_id'], 'name': r['name'],
                        'value': _value(panel, r)} for r in branch[:limit])
        return out


class CannedPool(Pool):
    """A pool that answers every statement with one fixed row set, in the order given."""

    def __init__(self, rows):
        super().__init__([])
        self.canned = rows

    def answer(self, sql, params):
        return list(self.canned)


class FailingPool(Pool):
    """A pool whose first panel statement raises: the connection must survive it."""

    def __init__(self, rows):
        super().__init__(rows)
        self.fail = True

    def answer(self, sql, params):
        if self.fail:
            self.fail = False
            raise RuntimeError('statement failed')
        return super().answer(sql, params)


class Bot:
    """A bot whose ``get_members`` mirrors the real contract: caches answer, REST only on fetch."""

    def __init__(self, member_delay: float = 0.0, lookup_delay: float = 0.0,
                 members: dict | None = None):
        self.log = logging.getLogger('test.userstats.highscore')
        self.node = SimpleNamespace()
        self.pool = None
        self.apool: Pool | None = None
        self.member_delay = member_delay
        self.lookup_delay = lookup_delay
        self.members = dict(members or {})
        self.member_calls: list[list[int]] = []
        self.member_fetches: list[bool] = []
        self.rest_calls: list[list[int]] = []

    async def get_members(self, discord_ids, fetch: bool = True):
        ids = [int(discord_id) for discord_id in discord_ids]
        self.member_calls.append(ids)
        self.member_fetches.append(fetch)
        if self.lookup_delay:
            await asyncio.sleep(self.lookup_delay)
        found = {i: self.members[i] for i in ids if i in self.members}
        missing = [i for i in ids if i not in self.members]
        if fetch and missing:
            self.rest_calls.append(missing)
            if self.member_delay:
                await asyncio.sleep(self.member_delay)
        return found


class Embed:
    def __init__(self):
        self.title = 'Highscore (TOP 10)'
        self.description = None
        self.footer = SimpleNamespace(text=None)


def build(rows=ROWS, member_delay: float = 0.0, lookup_delay: float = 0.0, members: dict | None = None):
    pool = Pool(rows)
    bot = Bot(member_delay, lookup_delay, members)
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
    """The ranking the element handed to ``barh``, as it will read on the chart."""
    labels, values = axes.barh.call_args[0]
    return list(zip(reversed(list(labels)), reversed(list(values))))


async def render_report(env, limit=10, period=None, server_name=SERVER):
    """One report render: the playtime element and the eight kill-type elements, as the graph does."""
    env.figure = object()  # the graph creates one figure per render
    flt = PeriodFilter(period)
    playtime = element(HighscorePlaytime, env)
    elements = {kill_type: element(HighscoreElement, env) for kill_type in KILL_PANELS}
    await asyncio.gather(
        playtime.render(None, server_name, limit, flt),
        *[elements[k].render(None, server_name, limit, k, flt) for k in KILL_PANELS],
    )
    return playtime, elements


def panel_statement(pool) -> tuple[str, dict]:
    """The one statement the nine panels rank from, and the binds it was executed with."""
    matches = [(sql, params) for sql, params in pool.executed if 'WITH pilots AS MATERIALIZED' in sql]
    assert len(matches) == 1, matches
    return matches[0]


# ------------------------------------------------------------------------- the sort's memory

@pytest.mark.asyncio
async def test_the_panel_statement_runs_in_a_transaction_that_begins_with_set_local_work_mem():
    """The statement is sized for its own transaction, and that transaction closes behind it."""
    env, _, pool = build()
    await render_report(env)
    assert PANEL_WORK_MEM == '32MB', PANEL_WORK_MEM
    assert pool.events == ['begin', 'set-local', 'statement', 'commit'], pool.events
    assert pool.settings == [f"SET LOCAL work_mem = '{PANEL_WORK_MEM}'"], pool.settings
    #: the size was in force while the statement ran, not only around it
    assert pool.work_mem_seen == [PANEL_WORK_MEM], pool.work_mem_seen


@pytest.mark.asyncio
@pytest.mark.parametrize('period', [None, 'week'])
async def test_both_sources_size_the_statement_the_same_way(period):
    """The per-pilot view and the raw sessions both spill at the default, so both are sized."""
    env, _, pool = build()
    await render_report(env, period=period)
    sql, _ = panel_statement(pool)
    if period is None:
        assert VIEW_SOURCE in sql, sql
    else:
        assert f'FROM {RAW_SOURCE}' in sql, sql
    assert pool.settings == [f"SET LOCAL work_mem = '{PANEL_WORK_MEM}'"], pool.settings
    assert pool.events == ['begin', 'set-local', 'statement', 'commit'], pool.events


@pytest.mark.asyncio
async def test_the_sort_memory_is_the_module_constant_not_a_literal_at_the_call_site(monkeypatch):
    """Change the constant and the statement follows it: the size is written down once."""
    monkeypatch.setattr(highscore, 'PANEL_WORK_MEM', '96MB')
    env, _, pool = build()
    await render_report(env)
    assert pool.settings == ["SET LOCAL work_mem = '96MB'"], pool.settings
    sql, _ = panel_statement(pool)
    assert 'work_mem' not in sql.lower(), sql


@pytest.mark.asyncio
async def test_the_sort_memory_is_back_to_the_server_default_once_the_statement_is_done():
    """``SET LOCAL`` reverts at the end of its transaction: the pooled connection is unchanged."""
    env, _, pool = build()
    await render_report(env)
    conn = pool.connections[-1]
    assert conn.open == 0, conn.open
    assert (await conn.execute('SHOW work_mem')).fetchone() == (DEFAULT_WORK_MEM,), conn.work_mem


@pytest.mark.asyncio
async def test_a_statement_that_raises_still_leaves_the_connection_usable():
    """A failed statement rolls its transaction back, and the next use of the connection works."""
    pool = FailingPool(ROWS)
    bot = Bot()
    bot.apool = pool
    with pytest.raises(RuntimeError):
        await fetch_panel_rows(pool, bot, SERVER, PeriodFilter(None), 10)
    conn = pool.connections[-1]
    assert conn.open == 0, conn.open
    assert pool.events == ['begin', 'set-local', 'statement', 'rollback'], pool.events
    assert (await conn.execute('SHOW work_mem')).fetchone() == (DEFAULT_WORK_MEM,), conn.work_mem
    rows = await fetch_panel_rows(pool, bot, SERVER, PeriodFilter(None), 10)
    assert rows, 'the connection answered nothing after the failure'
    assert pool.work_mem_seen == [PANEL_WORK_MEM, PANEL_WORK_MEM], pool.work_mem_seen
    assert pool.events[-1] == 'commit', pool.events


# ----------------------------------------------------------------------------------------- pins

def test_playtime_is_the_ninth_panel_and_every_element_shares_one_fetch():
    """Playtime ranks inside the panel statement, and one figure still issues one statement."""
    assert len(PANELS) == 9, PANELS
    assert PANELS[-1] == 'Playtime', PANELS
    assert set(PANELS) == set(KILL_PANELS) | {'Playtime'}
    assert issubclass(HighscorePlaytime, HighscorePanelBase)
    assert issubclass(HighscoreElement, HighscorePanelBase)


def test_the_unfiltered_source_is_the_per_pilot_view():
    """``mv_statistics`` gives one row per player, slot, side and tail: the view, one per pilot."""
    assert _source('1 = 1', 'X') == (VIEW_SOURCE, ['s.server_name = %(server_name)s', '1 = 1'])
    assert _source('1 = 1', '') == (VIEW_SOURCE, ['1 = 1'])
    assert _source("s.hop_on > now()", 'X') == (RAW_SOURCE, ['s.player_ucid = p.ucid',
                                                           's.mission_id = m.id',
                                                           'm.server_name = %(server_name)s',
                                                           's.hop_on > now()'])


@pytest.mark.asyncio
async def test_every_statement_reads_the_pilot_view_and_never_the_raw_sessions():
    """The point of the change: no ``statistics`` scan and no ``missions`` join for a full period."""
    env, _, pool = build()
    await render_report(env)
    statements = [sql for sql, _ in pool.executed]
    assert statements, 'the render issued no statement'
    for sql in statements:
        assert VIEW_SOURCE in sql, sql
        assert 'FROM mv_statistics' not in sql, sql
        assert 'FROM statistics' not in sql, sql
        assert 'missions' not in sql, sql
        assert sql.count(' FROM mv_site_pilot_totals s') == 2, sql
        # the efficiency gate bounds a PILOT's total playtime against the view
        assert 'FILTER (WHERE s.playtime >= 3600)' in sql, sql


@pytest.mark.asyncio
async def test_one_render_issues_one_statement_for_all_nine_panels():
    """The playtime aggregate is a branch of the panel statement, not a second scan."""
    env, _, pool = build()
    await render_report(env)
    statements = [sql for sql, _ in pool.executed]
    assert len(statements) == 1, statements
    sql, _ = panel_statement(pool)
    assert sql.count('WITH pilots AS MATERIALIZED') == 1, sql
    assert "'Playtime' AS panel" in sql, sql


@pytest.mark.asyncio
async def test_the_aggregate_is_computed_once_into_a_materialized_cte():
    """Without MATERIALIZED Postgres may inline the CTE and aggregate once per branch."""
    env, _, pool = build()
    await render_report(env)
    sql, _ = panel_statement(pool)
    assert 'WITH pilots AS MATERIALIZED (' in sql, sql
    assert sql.count(' FROM mv_site_pilot_totals s') == 2, sql


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [1, 3, 10])
async def test_the_statement_returns_at_most_one_page_per_panel(limit):
    """Nine branches, each truncated to the limit: the whole point of the card."""
    pool = Pool(MANY)
    rows = await fetch_panel_rows(pool, Bot(), SERVER, PeriodFilter(None), limit)
    assert len(rows) <= len(PANELS) * limit, len(rows)
    for panel in PANELS:
        assert 0 < len(panel_rows(rows, panel)) <= limit, panel
    assert 'Outsider' not in [row['name'] for row in rows]
    # every panel has more candidates than the limit in MANY, so each branch is actually full
    assert len(rows) == len(PANELS) * limit, len(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [1, 3, 10])
async def test_every_branch_orders_by_value_and_limits_to_the_bound_parameter(limit):
    """The LIMIT is in every one of the nine branches and bound, never interpolated."""
    env, _, pool = build()
    await render_report(env, limit=limit)
    sql, params = panel_statement(pool)
    assert sql.count('ORDER BY value DESC, name LIMIT %(limit)s') == len(PANELS), sql
    assert sql.count(' AS panel') == len(PANELS), sql
    for panel in PANELS:
        assert f"'{panel}' AS panel" in sql, panel
    assert params['limit'] == limit, params
    assert 'LIMIT %(limit)s' in sql


@pytest.mark.asyncio
async def test_python_plots_the_order_the_statement_returned():
    """A canned result deliberately out of ranking order must be plotted exactly as it arrived."""
    env, _, _ = build()
    env.figure = object()
    canned = [
        {'panel': 'Air Targets', 'discord_id': '1', 'name': 'Alice', 'value': 10},
        {'panel': 'Air Targets', 'discord_id': '5', 'name': 'Erin', 'value': 3},
        {'panel': 'Air Targets', 'discord_id': '2', 'name': 'Bob', 'value': 6},
    ]
    env.bot.apool = CannedPool(canned)
    el = element(HighscoreElement, env)
    await el.render(None, SERVER, 10, 'Air Targets', PeriodFilter(None))
    assert plotted(el.axes) == [('Alice', 10), ('Erin', 3), ('Bob', 6)]


@pytest.mark.asyncio
async def test_every_panel_ranks_from_the_one_shared_result():
    """Nine panels, one fetch: each one takes its own rows out of the same ordered result."""
    env, _, pool = build()
    _, elements = await render_report(env)
    assert len(pool.executed) == 1, pool.executed
    sql, params = panel_statement(pool)
    rows = pool.answer(sql, params)
    for kill_type in KILL_PANELS:
        assert [r['name'] for r in panel_rows(rows, kill_type)] == \
               [name for name, _ in EXPECTED[kill_type]], kill_type
        assert plotted(elements[kill_type].axes) == EXPECTED[kill_type], kill_type


@pytest.mark.asyncio
@pytest.mark.parametrize('kill_type', KILL_PANELS)
async def test_each_panel_plots_its_hand_written_top_three(kill_type):
    env, _, _ = build()
    _, elements = await render_report(env, limit=3)
    assert plotted(elements[kill_type].axes) == EXPECTED[kill_type][:3]


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [1, 2, 3, 5])
async def test_the_limit_truncates_every_panel(limit):
    env, _, _ = build()
    playtime, elements = await render_report(env, limit=limit)
    for kill_type in KILL_PANELS:
        assert plotted(elements[kill_type].axes) == EXPECTED[kill_type][:limit], kill_type
    assert len(playtime.axes.barh.call_args[0][0]) == min(limit, len(EXPECTED['Playtime']))


@pytest.mark.asyncio
async def test_the_playtime_panel_issues_no_statement_and_plots_the_shared_rows():
    """No aggregate of its own: its bars are the ``Playtime`` branch of the panel statement."""
    env, _, pool = build()
    playtime, _ = await render_report(env, limit=10)
    assert len(pool.executed) == 1, [sql for sql, _ in pool.executed]
    sql, params = panel_statement(pool)
    assert "'Playtime' AS panel" in sql
    assert 'playtime AS value' in sql, sql
    shared = panel_rows(pool.answer(sql, params), 'Playtime')
    # the bars are the shared rows, lowest first because the chart draws bottom-up, and in hours
    labels, values = playtime.axes.barh.call_args[0]
    assert list(labels) == [r['name'] for r in reversed(shared)]
    assert list(values) == [r['value'] / 3600 for r in reversed(shared)]
    assert list(values) == [0.5, 1.0, 1.0, 2.0, 2.0]
    assert playtime.axes.set_title.call_args[0][0] == 'Longest Playtimes'


@pytest.mark.asyncio
async def test_a_later_render_of_the_same_report_fetches_again():
    """The share is one render wide: paginating back to a server must not serve cached rows."""
    env, _, pool = build()
    await render_report(env)
    assert len(pool.executed) == 1, pool.executed
    await render_report(env)
    assert len(pool.executed) == 2, pool.executed


@pytest.mark.asyncio
async def test_a_player_of_another_server_never_ranks():
    """Frank outranks everybody on every panel and must still be absent: the server filter holds."""
    env, _, pool = build()
    _, elements = await render_report(env)
    for kill_type in KILL_PANELS:
        names = [name for name, _ in plotted(elements[kill_type].axes)]
        assert 'Frank' not in names, kill_type
        assert names == [name for name, _ in EXPECTED[kill_type]], kill_type
    assert all('%(server_name)s' in sql for sql, _ in pool.executed), pool.executed


@pytest.mark.asyncio
async def test_a_period_filter_still_reads_the_raw_sessions():
    """The view has no ``hop_on``/``hop_off`` and no mission, so a period must not use it."""
    env, _, pool = build()
    await render_report(env, period='week')
    statements = [sql for sql, _ in pool.executed]
    assert len(statements) == 1, statements
    for sql in statements:
        assert f'FROM {RAW_SOURCE}' in sql, sql
        assert 'FROM statistics' not in sql, sql
        assert 'mv_site_pilot_totals' not in sql, sql
        assert "s.hop_on > ((now() AT TIME ZONE 'utc') - interval '1 week')" in sql, sql
        # against the raw sessions the gate bounds one airframe group, not a pilot's total
        assert 'FILTER (WHERE EXTRACT(EPOCH' in sql, sql


@pytest.mark.asyncio
async def test_the_playtime_panel_follows_the_period_filter_into_the_raw_sessions():
    """The playtime branch comes from the same statement, so it narrows with the same predicate."""
    env, _, pool = build()
    playtime, _ = await render_report(env, period='week', limit=10)
    sql, _ = panel_statement(pool)
    assert 'mv_site_pilot_totals' not in sql
    labels, values = playtime.axes.barh.call_args[0]
    assert list(labels) == ['Dave', 'Erin', 'Bob', 'Carol', 'Alice']
    assert list(values) == [0.5, 1.0, 1.0, 2.0, 2.0]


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


# ------------------------------------------------------------------- one row per pilot

def _halves(body: str) -> tuple[str, str]:
    """The unlinked and the linked half of the view statement."""
    unlinked, linked = body.split('UNION ALL')
    return ' '.join(unlinked.split()), ' '.join(linked.split())


def test_the_unlinked_half_reads_the_view_row_by_row_and_only_the_linked_half_aggregates():
    """Two accounts are two pilots: the half that reads them carries no aggregate at all."""
    unlinked, linked = _halves(_pilot_rows('1 = 1', SERVER, PeriodFilter(None)))
    assert 'SUM(' not in unlinked, unlinked
    assert 'GROUP BY' not in unlinked, unlinked
    assert "p.discord_id = '-1'" in unlinked, unlinked
    assert 's.playtime AS playtime' in unlinked, unlinked
    assert unlinked.count('FROM mv_site_pilot_totals s') == 1, unlinked
    # every panel column is the account's own value, under the same names as the summed half
    for column in ('kills_air', 'kills_ships', 'kills_sams', 'kills_ground', 'kills', 'pvp',
                   'crashes', 'deaths_total', 'deaths_pvp', 'playtime', 'kills_over_hour',
                   'crashes_over_hour', 'playtime_over_hour'):
        assert f' AS {column}' in unlinked, column
        assert f' AS {column}' in linked, column


def test_the_linked_half_merges_one_discord_id_and_is_the_only_aggregate():
    """Accounts the database links to one id are one pilot, labelled by the member's own name."""
    unlinked, linked = _halves(_pilot_rows('1 = 1', SERVER, PeriodFilter(None)))
    assert "p.discord_id <> '-1'" in linked, linked
    assert linked.count('GROUP BY p.discord_id') == 1, linked
    assert 'SUM(' in linked, linked
    assert "max(COALESCE(p.name, 'Unknown')) AS name" in linked, linked
    assert 'max(COALESCE(p.name, \'Unknown\')) AS name' not in unlinked, unlinked


@pytest.mark.asyncio
async def test_the_unfiltered_statement_groups_nothing_but_the_linked_half():
    """The sort this card removes: no ``GROUP BY`` over the whole view, only over the linked half."""
    env, _, pool = build()
    await render_report(env)
    sql, _ = panel_statement(pool)
    assert sql.count('GROUP BY') == 1, sql
    assert 'GROUP BY p.discord_id' in sql, sql
    assert 'GROUP BY 1, 2' not in sql, sql
    assert 'GROUP BY' not in sql.split('UNION ALL')[0], sql


def test_the_row_half_gates_the_same_columns_the_summed_half_filters():
    """The unlinked half leaves the over-an-hour columns NULL below the gate, as the FILTER does."""
    columns = _row_columns()
    assert 's.playtime AS playtime' in columns, columns
    assert ' SUM(' not in columns, columns
    for column in ('kills', 'crashes', 'playtime'):
        assert f'CASE WHEN s.playtime >= 3600 THEN s.{column} END AS ' \
               f'{column}_over_hour' in columns, columns


def test_the_filtered_statement_groups_one_account_and_still_aggregates_its_sessions():
    """The raw sessions group by the account, so two unlinked accounts of one name stay two rows."""
    body = ' '.join(_pilot_rows('s.hop_on > now()', SERVER, PeriodFilter('week')).split())
    assert "GROUP BY CASE WHEN p.discord_id = '-1' THEN s.player_ucid" in body, body
    assert 'ELSE p.discord_id::text END' in body, body
    assert 'UNION ALL' not in body, body
    for column in ('kills_air', 'kills_ships', 'kills_sams', 'kills_ground', 'kills', 'pvp',
                   'crashes', 'deaths_total', 'deaths_pvp', 'playtime'):
        assert f' AS {column}' in body, column
    assert body.count('SUM(') >= 9, body
    assert 'max(COALESCE(p.name, \'Unknown\')) AS name' in body, body


# ------------------------------------------------------------------ the same pins, live

#: ``DCSSB_TEST_PG_URL``: the statement is SQL against these two relation shapes, and only a real
#: PostgreSQL can say whether the halves union into one column list or whether the group key is legal.
LIVE_DSN = os.environ.get('DCSSB_TEST_PG_URL')
needs_pg = pytest.mark.skipif(
    not LIVE_DSN, reason='no DCSSB_TEST_PG_URL set -- the pilot statement is not exercised live here')

#: The relations the statement reads, in the shape it reads them: the view is a plain table here.
LIVE_DDL = """
CREATE TABLE players (ucid TEXT PRIMARY KEY, discord_id BIGINT NOT NULL DEFAULT -1, name TEXT);
CREATE TABLE missions (id INTEGER PRIMARY KEY, server_name TEXT);
CREATE TABLE statistics (
    mission_id INTEGER, player_ucid TEXT, hop_on TIMESTAMP, hop_off TIMESTAMP,
    kills INTEGER, pvp INTEGER, crashes INTEGER, kills_planes INTEGER, kills_helicopters INTEGER,
    kills_ships INTEGER, kills_sams INTEGER, kills_ground INTEGER, deaths_pvp INTEGER,
    deaths_planes INTEGER, deaths_helicopters INTEGER, deaths_ships INTEGER, deaths_sams INTEGER,
    deaths_ground INTEGER);
CREATE TABLE mv_site_pilot_totals (
    server_name TEXT, player_ucid TEXT, playtime DOUBLE PRECISION,
    kills INTEGER, pvp INTEGER, crashes INTEGER, kills_planes INTEGER, kills_helicopters INTEGER,
    kills_ships INTEGER, kills_sams INTEGER, kills_ground INTEGER, deaths_pvp INTEGER,
    deaths_planes INTEGER, deaths_helicopters INTEGER, deaths_ships INTEGER, deaths_sams INTEGER,
    deaths_ground INTEGER);
"""

#: One row per pilot as the CTE produces it, for the assertions below.
PILOT_QUERY = "SELECT discord_id, name, kills, playtime FROM pilots"


def live_rows(sql: str, seed: str, params: dict | None = None) -> list[tuple]:
    """Run one statement against a throwaway schema, seeded with ``seed``, and drop it again."""
    psycopg = pytest.importorskip('psycopg')
    schema = f'highscore_pilots_{uuid.uuid4().hex[:10]}'
    with psycopg.connect(LIVE_DSN, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        try:
            conn.execute(f'SET search_path TO "{schema}"')
            for statement in filter(str.strip, LIVE_DDL.split(';')):
                conn.execute(statement)
            for statement in filter(str.strip, seed.split(';')):
                conn.execute(statement)
            return conn.execute(sql, params or {'server_name': SERVER}).fetchall()
        finally:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


#: One unlinked pair sharing a stored name, one linked pair sharing another, and a linked account
#: carrying the unlinked pair's name. The view already holds one row per account.
LIVE_SEED = """
INSERT INTO players VALUES
    ('u1', -1, 'Twin'), ('u2', -1, 'Twin'), ('u3', 100, 'Linked'),
    ('u4', 100, 'Linked'), ('u5', 200, 'Twin');
INSERT INTO mv_site_pilot_totals
    (server_name, player_ucid, playtime, kills, pvp, crashes, kills_planes, kills_helicopters,
     kills_ships, kills_sams, kills_ground, deaths_pvp, deaths_planes, deaths_helicopters,
     deaths_ships, deaths_sams, deaths_ground)
VALUES
    ('TestServer', 'u1', 3600, 10, 0, 0, 10, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    ('TestServer', 'u2', 7200, 4, 0, 0, 4, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    ('TestServer', 'u3', 1000, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    ('TestServer', 'u4', 500, 2, 0, 0, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    ('TestServer', 'u5', 1800, 7, 0, 0, 7, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
"""


@needs_pg
def test_live_a_same_name_unlinked_pair_is_two_rows_and_a_linked_pair_is_one_row():
    body = _pilot_rows('1 = 1', SERVER, PeriodFilter(None))
    rows = live_rows(f"WITH pilots AS MATERIALIZED ({body}) {PILOT_QUERY} "
                     "ORDER BY name, discord_id, kills", LIVE_SEED)
    twins = sorted((row for row in rows if row[1] == 'Twin'), key=lambda row: (row[0], row[2]))
    # the unlinked pair keeps its own numbers beside the linked namesake's
    assert len(twins) == 3, twins
    assert [row[0] for row in twins] == [-1, -1, 200], twins
    assert [(row[2], row[3]) for row in twins[:2]] == [(4, 7200), (10, 3600)], twins
    assert (twins[2][2], twins[2][3]) == (7, 1800), twins
    # the linked pair collapses into its Discord id, with both accounts' numbers summed
    linked = [row for row in rows if row[0] == 100]
    assert len(linked) == 1, linked
    assert (linked[0][2], linked[0][3]) == (3, 1500), linked
    assert len(rows) == 4, rows


@needs_pg
def test_live_every_panel_applies_its_own_limit_to_the_pilot_rows():
    body = _pilot_rows('1 = 1', SERVER, PeriodFilter(None))
    statement = f"WITH pilots AS MATERIALIZED ({body}) {_panel_branches()}"
    rows = live_rows(statement, LIVE_SEED, {'server_name': SERVER, 'limit': 1})
    panels = [row[0] for row in rows]
    assert len(panels) == len(set(panels)), panels
    assert len(rows) == len(panels) <= len(PANELS), panels


#: Two sessions for one unlinked account, one for another account of the same name, and one for
#: each account of a linked pair: the filtered path must aggregate the sessions, not the names.
LIVE_SESSION_SEED = """
INSERT INTO players VALUES
    ('u1', -1, 'Twin'), ('u2', -1, 'Twin'), ('u3', 100, 'Linked'), ('u4', 100, 'Linked');
INSERT INTO missions VALUES (1, 'TestServer');
INSERT INTO statistics
    (mission_id, player_ucid, hop_on, hop_off, kills, pvp, crashes, kills_planes,
     kills_helicopters, kills_ships, kills_sams, kills_ground, deaths_pvp, deaths_planes,
     deaths_helicopters, deaths_ships, deaths_sams, deaths_ground)
VALUES
    (1, 'u1', now() - interval '3 days', now() - interval '3 days' + interval '1 hour',
     3, 0, 0, 3, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    (1, 'u1', now() - interval '2 days', now() - interval '2 days' + interval '1 hour',
     4, 0, 0, 4, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    (1, 'u2', now() - interval '2 days', now() - interval '2 days' + interval '1 hour',
     5, 0, 0, 5, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    (1, 'u3', now() - interval '2 days', now() - interval '2 days' + interval '1 hour',
     2, 0, 0, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    (1, 'u4', now() - interval '2 days', now() - interval '2 days' + interval '2 hours',
     6, 0, 0, 6, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
"""


@needs_pg
def test_live_the_filtered_statement_aggregates_sessions_and_keeps_a_same_name_pair_apart():
    body = _pilot_rows("s.hop_on > ((now() AT TIME ZONE 'utc') - interval '1 week')", SERVER,
                       PeriodFilter('week'))
    rows = live_rows(f"WITH pilots AS MATERIALIZED ({body}) {PILOT_QUERY} ORDER BY kills", LIVE_SESSION_SEED)
    twins = [row for row in rows if row[1] == 'Twin']
    assert len(twins) == 2, twins                       # one bar per account, not one per name
    assert [row[0] for row in twins] == [-1, -1], twins
    assert sorted((row[2], int(row[3])) for row in twins) == [(5, 3600), (7, 7200)], twins
    linked = [row for row in rows if row[0] == 100]
    assert len(linked) == 1, linked                      # two sessions, one pilot
    assert (linked[0][2], int(linked[0][3])) == (8, 10800), linked


# -------------------------------------------------------------------- the member timing figure

#: The line the render of a report logs, with every field pinned by name and by position.
TIMING_LINE = re.compile(
    r'^(?P<filename>[^:]+): data/query (?P<data>\d+) ms \(members (?P<members>\d+) ms\), '
    r'plot (?P<plot>\d+) ms, total (?P<total>\d+) ms$'
)


class TimedReport(Report):
    """A report with no elements: the render spends only the time this test charges to it."""

    def __init__(self, member_sleep: float, data_sleep: float, plot_ms: float,
                 member_overcharge_ms: float = 0.0):
        self.bot = cast(Any, SimpleNamespace())
        self.log = logging.getLogger('test.report.timing')
        self.apool = None
        self.env = ReportEnv(self.bot)
        self.filename = 'timing.json'
        self.report_def = {}
        self.member_sleep = member_sleep
        self.data_sleep = data_sleep
        self.plot_ms = plot_ms
        self.member_overcharge_ms = member_overcharge_ms

    async def _render_report(self, report_def: dict, env: ReportEnv, kwargs: dict) -> ReportEnv:
        with report_member_lookup(env):
            await asyncio.sleep(self.member_sleep)
        if self.member_overcharge_ms:
            # a lookup window is opened before its await and so always sits inside its own render;
            # a figure past the render can only be written to the counter directly
            ended = time.perf_counter()
            spans = getattr(env, 'members_spans', None) or []
            spans.append((ended, ended + self.member_overcharge_ms / 1000))
            setattr(env, 'members_spans', spans)
        await asyncio.sleep(self.data_sleep)
        add_report_plot_ms(env, self.plot_ms)
        return env


def timing_fields(caplog) -> tuple[str, dict]:
    """The last line the report logged, and its fields by name."""
    lines = [record.getMessage() for record in caplog.records
             if record.name == 'test.report.timing' and 'data/query' in record.getMessage()]
    assert lines, 'the render logged no timing line'
    match = TIMING_LINE.match(lines[-1])
    assert match, lines[-1]
    return lines[-1], match.groupdict()


def test_the_member_counter_is_reset_with_the_other_timing():
    """A second render of the same env must not add to the first render's member figure."""
    env = cast(ReportEnv, SimpleNamespace())
    with report_member_lookup(env):
        time.sleep(0.05)
    add_report_plot_ms(env, 30.0)
    assert report_members_ms(env) >= 40
    reset_report_timing(env)
    assert report_members_ms(env) == 0.0
    assert report_plot_ms(env) == 0.0


@pytest.mark.asyncio
async def test_the_timing_line_carries_the_member_figure_beside_the_existing_fields(caplog):
    """The line gains one figure and keeps ``data/query``, ``plot`` and ``total`` where they were."""
    report = TimedReport(member_sleep=0.02, data_sleep=0.04, plot_ms=15.0)
    with caplog.at_level(logging.DEBUG, logger='test.report.timing'):
        await report._render()
    _, fields = timing_fields(caplog)
    assert fields['filename'] == 'timing.json'
    assert 15 <= int(fields['members']) <= int(fields['data']), fields
    assert fields['plot'] == '15'
    # the member figure is a part of data/query, and data/query plus plot is the total
    assert int(fields['members']) <= int(fields['data'])
    assert int(fields['data']) >= 20, fields
    assert abs(int(fields['data']) + int(fields['plot']) - int(fields['total'])) <= 1, fields


@pytest.mark.asyncio
async def test_a_render_that_resolves_no_members_logs_members_zero(caplog):
    """The first pin: no member lookup, ``members 0 ms``. The field stays, the figure is zero."""
    report = TimedReport(member_sleep=0.0, data_sleep=0.01, plot_ms=0.0)
    with caplog.at_level(logging.DEBUG, logger='test.report.timing'):
        await report._render()
    _, fields = timing_fields(caplog)
    # the lookup context carries the clock read and a zero-length sleep: on a coarse clock that can
    # round to 1 ms, which is still "no member work" rather than a missing figure
    assert int(fields['members']) <= 1, fields
    assert int(fields['data']) >= 1, fields


@pytest.mark.asyncio
async def test_the_member_figure_never_outgrows_the_data_total(caplog):
    """The second pin: a charged figure past the whole render is clamped to data/query."""
    report = TimedReport(member_sleep=0.0, data_sleep=0.01, plot_ms=0.0, member_overcharge_ms=10_000.0)
    with caplog.at_level(logging.DEBUG, logger='test.report.timing'):
        await report._render()
    _, fields = timing_fields(caplog)
    assert fields['members'] == fields['data'], fields
    assert int(fields['members']) < 10_000, fields


@pytest.mark.asyncio
async def test_both_highscore_panels_charge_their_member_lookup_to_the_counter():
    """Nine elements, nine lookups of the same render: the figure is the time they overlap."""
    delay = 0.02
    env, bot, _ = build(lookup_delay=delay)
    started = time.perf_counter()
    await render_report(env)
    wall_ms = (time.perf_counter() - started) * 1000
    counted = report_members_ms(cast(ReportEnv, env))
    assert len(bot.member_calls) == len(PANELS), bot.member_calls
    assert all(bot.member_calls), 'an element looked up no id'
    assert counted >= 0.5 * delay * 1000, counted
    # concurrent lookups share one window: the figure can never outgrow the render that holds it
    assert counted <= wall_ms, (counted, wall_ms)


@pytest.mark.asyncio
async def test_overlapping_member_lookups_are_counted_once():
    """Nine elements look up at once; the figure is the window, not nine durations."""
    env = cast(ReportEnv, SimpleNamespace())

    async def lookup():
        with report_member_lookup(env):
            await asyncio.sleep(0.03)

    started = time.perf_counter()
    await asyncio.gather(*[lookup() for _ in range(5)])
    wall_ms = (time.perf_counter() - started) * 1000
    counted = report_members_ms(env)
    assert counted >= 20, counted
    assert counted <= wall_ms, (counted, wall_ms)
    assert counted < 5 * 30 * 0.5, counted


@pytest.mark.asyncio
async def test_partly_overlapping_member_windows_report_their_union():
    """Two 100 ms windows overlapping for 50 ms report their union, 150 ms, not 200 ms."""
    env = cast(ReportEnv, SimpleNamespace())

    async def lookup(delay: float):
        await asyncio.sleep(delay)
        with report_member_lookup(env):
            await asyncio.sleep(0.1)

    await asyncio.gather(lookup(0.0), lookup(0.05))
    counted = report_members_ms(env)
    assert 140 <= counted <= 200, counted


@pytest.mark.asyncio
async def test_a_member_lookup_that_raises_is_charged_its_own_window():
    """The window closes in the finally, so a failed lookup still costs what it spent."""
    env = cast(ReportEnv, SimpleNamespace())

    async def lookup():
        with report_member_lookup(env):
            await asyncio.sleep(0.03)
            raise RuntimeError('the lookup failed')

    with pytest.raises(RuntimeError):
        await lookup()
    counted = report_members_ms(env)
    assert 20 <= counted <= 200, counted


@pytest.mark.asyncio
async def test_sequential_member_lookups_add_up():
    """Two lookups of one render that do not overlap spend both of their durations."""
    env = cast(ReportEnv, SimpleNamespace())

    async def lookup():
        with report_member_lookup(env):
            await asyncio.sleep(0.03)

    await lookup()
    await lookup()
    counted = report_members_ms(env)
    assert counted >= 50, counted
    assert counted < 2 * 30 * 2, counted


@pytest.mark.asyncio
async def test_a_highscore_render_without_rows_logs_members_zero():
    """The first pin on the real elements: no rows, no ids, the figure formats to ``0 ms``."""
    env, bot, _ = build(rows=[], member_delay=0.0)
    await render_report(env)
    assert len(bot.member_calls) == len(PANELS)
    assert all(call == [] for call in bot.member_calls), bot.member_calls
    assert f'{report_members_ms(cast(ReportEnv, env)):.0f} ms' == '0 ms'


# --------------------------------------------------------- the labels come from the caches alone

@pytest.mark.asyncio
async def test_every_member_lookup_reads_the_caches_only():
    """The pin: ``get_members`` is asked with ``fetch=False``, so no id costs a REST round trip."""
    env, bot, _ = build(member_delay=0.02)
    await render_report(env)
    assert len(bot.member_fetches) == len(PANELS), bot.member_fetches
    assert bot.member_fetches == [False] * len(PANELS), bot.member_fetches
    assert bot.rest_calls == [], bot.rest_calls


@pytest.mark.asyncio
async def test_a_render_whose_ids_are_all_uncached_labels_every_row_with_its_stored_name():
    """The pin: ids no cache holds resolve nothing and label their rows with the stored name."""
    env, bot, _ = build(member_delay=0.05)
    playtime, elements = await render_report(env)
    assert bot.rest_calls == [], bot.rest_calls
    labels, values = playtime.axes.barh.call_args[0]
    assert list(labels) == ['Dave', 'Erin', 'Bob', 'Carol', 'Alice'], labels
    assert list(values) == [0.5, 1.0, 1.0, 2.0, 2.0], values
    for kill_type in KILL_PANELS:
        assert plotted(elements[kill_type].axes) == EXPECTED[kill_type], kill_type


@pytest.mark.asyncio
async def test_a_cached_member_still_supplies_the_display_name():
    """The pin: an id the cache answers is labelled with its display name, not the stored one."""
    env, bot, _ = build(members={1: SimpleNamespace(display_name='Alice [VFW]')})
    playtime, _ = await render_report(env)
    labels, _ = playtime.axes.barh.call_args[0]
    assert list(labels) == ['Dave', 'Erin', 'Bob', 'Carol', 'Alice [VFW]'], labels
    #: the cached id is looked up by the elements that rank Alice, the others never
    assert any(1 in call for call in bot.member_calls), bot.member_calls
    assert bot.rest_calls == [], bot.rest_calls


@pytest.mark.asyncio
async def test_a_render_with_no_cached_members_keeps_the_member_figure_near_zero():
    """The pin: with no REST call the figure is the cache read, not nine times a round trip."""
    delay = 0.05
    env, bot, _ = build(member_delay=delay)
    await render_report(env)
    counted = report_members_ms(cast(ReportEnv, env))
    assert bot.rest_calls == [], bot.rest_calls
    assert counted < 0.5 * delay * 1000, counted
