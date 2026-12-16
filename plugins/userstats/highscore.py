"""The per-server highscore report: one chart per panel, ranked by the database.

Every panel of one render ranks the same set of pilots, computed once by :func:`fetch_panel_rows`;
the playtime panel reads its bars out of that result and issues no statement of its own.

A pilot is one account, except where the database links several accounts to one Discord id: those
merge into that id. An unlinked account (``players.discord_id = '-1'``) is therefore never merged
with another account, even one carrying the same stored name. Both sources apply that rule, so
every panel ranks the same thing.

The aggregate reads one of two relations. A filter that narrows nothing reads
``mv_site_pilot_totals``, one row per (server, pilot); a filter that narrows by time, mission,
theatre, campaign or squadron reads the raw ``statistics``/``missions`` rows, because the per-pilot
view has aggregated those columns away. ``EFFICIENCY_MIN_SECONDS`` therefore bounds a PILOT's total
playtime against the view, but one airframe group's playtime against the raw sessions.
"""
import asyncio
import discord
import math
import numpy as np

from core import report, utils
from core.report.elements import report_member_lookup
from decimal import Decimal
from matplotlib import colormaps
from psycopg.rows import dict_row

from .filter import StatisticsFilter


def compute_font_size(num_bars):
    if num_bars <= 10:
        return 10  # Default font size for 10 or fewer bars
    elif num_bars <= 20:
        return 10 - (num_bars - 10) * (3 / 10)  # Linear reduction
    else:
        return 7  # Minimum font size for 20 or more bars


def _escape_matplotlib_label(value: str) -> str:
    return (
        str(value)
        .replace('\\', r'\\')
        .replace('$', r'\$')
    )


#: The predicate a filter returns when it narrows nothing.
UNFILTERED = '1 = 1'

#: Flight seconds a pilot (view) or one airframe group (raw sessions) must reach to count towards
#: the efficiency panels.
EFFICIENCY_MIN_SECONDS = 3600

#: The memory the panel statement sorts with, set for that statement alone.
PANEL_WORK_MEM = '32MB'


def _work_mem_statement() -> str:
    """The ``SET LOCAL`` that sizes the panel statement's sort.

    Every branch ranks the pilot rows by ``value, name``, which is an external merge at the
    server's default of 4 MB once the window holds enough pilots; 32 MB is where the measurement
    flattened out and is what one panel statement runs at. The same setting covers the linked
    half's ``GROUP BY``.
    """
    return f"SET LOCAL work_mem = '{PANEL_WORK_MEM}'"


#: Seconds of one raw session, counting an open session up to now.
_HOP_SECONDS = "EXTRACT(EPOCH FROM (COALESCE(s.hop_off, NOW() AT TIME ZONE 'UTC') - s.hop_on))"

#: The kill columns shared by every source, as the sum over the rows one pilot contributed.
_AGGREGATE_HEAD = """
               SUM(s.kills_planes + s.kills_helicopters) AS kills_air,
               SUM(s.kills_ships) AS kills_ships,
               SUM(s.kills_sams) AS kills_sams,
               SUM(s.kills_ground) AS kills_ground,
               SUM(s.kills) AS kills,
               SUM(s.pvp) AS pvp,
               SUM(s.crashes) AS crashes,
               SUM(s.deaths_planes + s.deaths_helicopters + s.deaths_ships + s.deaths_sams +
                   s.deaths_ground) AS deaths_total,
               SUM(s.deaths_pvp) AS deaths_pvp"""

#: The same kill columns for a relation that already holds one row per pilot: no aggregate, so the
#: half that reads it cannot fold two accounts into one.
_ROW_HEAD = """
               (s.kills_planes + s.kills_helicopters) AS kills_air,
               s.kills_ships AS kills_ships,
               s.kills_sams AS kills_sams,
               s.kills_ground AS kills_ground,
               s.kills AS kills,
               s.pvp AS pvp,
               s.crashes AS crashes,
               (s.deaths_planes + s.deaths_helicopters + s.deaths_ships + s.deaths_sams +
                   s.deaths_ground) AS deaths_total,
               s.deaths_pvp AS deaths_pvp"""


def narrows_nothing(predicate: str) -> bool:
    """True when a filter predicate keeps every row.

    ``mv_site_pilot_totals`` aggregates away ``hop_on``/``hop_off``, the mission and the theatre, so
    a predicate that narrows by time or by mission cannot be expressed against it: only a filter
    that keeps everything may read the view.
    """
    return ' '.join(predicate.split()) == UNFILTERED


def _efficiency_gate(flt: StatisticsFilter) -> bool:
    """Whether the efficiency panels only count flight time of over an hour.

    Single-day and single-mission periods skip the gate.
    """
    return not (flt.period and (flt.period in ('day', 'today', 'yesterday')
                                or flt.period.startswith('mission_id:')))


def _panel_columns(uses_view: bool, gate: bool) -> str:
    """Every aggregate column the panels derive from, from the view or from the raw sessions."""
    if uses_view:
        playtime = 'SUM(s.playtime)'
        condition = f's.playtime >= {EFFICIENCY_MIN_SECONDS}'
    else:
        playtime = f'SUM({_HOP_SECONDS})'
        condition = f'{_HOP_SECONDS} >= {EFFICIENCY_MIN_SECONDS}'
    if gate:
        tail = f""",
               {playtime} AS playtime,
               SUM(s.kills) FILTER (WHERE {condition}) AS kills_over_hour,
               SUM(s.crashes) FILTER (WHERE {condition}) AS crashes_over_hour,
               {playtime} FILTER (WHERE {condition}) AS playtime_over_hour"""
    else:
        tail = f""",
               {playtime} AS playtime,
               SUM(s.kills) AS kills_over_hour,
               SUM(s.crashes) AS crashes_over_hour,
               {playtime} AS playtime_over_hour"""
    return _AGGREGATE_HEAD + tail


def _row_columns() -> str:
    """The same columns for one account's own row of the per-pilot view: no aggregate.

    The view holds one row per (server, account), so every column is the row's own value. Only a
    filter that narrows nothing reads the view, and such a filter always applies the efficiency
    gate, so the over-an-hour columns are NULL below it exactly as the ``FILTER`` leaves them on
    the summed half.
    """
    playtime = 's.playtime'
    condition = f'{playtime} >= {EFFICIENCY_MIN_SECONDS}'
    return _ROW_HEAD + f""",
               {playtime} AS playtime,
               CASE WHEN {condition} THEN s.kills END AS kills_over_hour,
               CASE WHEN {condition} THEN s.crashes END AS crashes_over_hour,
               CASE WHEN {condition} THEN {playtime} END AS playtime_over_hour"""


def _source(predicate: str, server_name: str) -> tuple[str, list[str]]:
    """The FROM clause and the WHERE conditions for one period."""
    if narrows_nothing(predicate):
        source = 'mv_site_pilot_totals s JOIN players p ON p.ucid = s.player_ucid'
        where = []
        server_column = 's.server_name'
    else:
        source = 'players p, statistics s, missions m'
        where = ['s.player_ucid = p.ucid', 's.mission_id = m.id']
        server_column = 'm.server_name'
    if server_name:
        where.append(f'{server_column} = %(server_name)s')
    where.append(predicate)
    return source, where


#: Every panel, in the order the one statement returns its branches.
PANELS = ('Air Targets', 'Ships', 'Air Defence', 'Ground Targets', 'KD-Ratio',
          'PvP-KD-Ratio', 'Most Efficient Killers', 'Most Wasteful Pilots', 'Playtime')

#: The aggregate each panel ranks by, computed against the ``pilots`` CTE.
_PANEL_VALUE = {
    'Air Targets': 'kills_air',
    'Ships': 'kills_ships',
    'Air Defence': 'kills_sams',
    'Ground Targets': 'kills_ground',
    'KD-Ratio': 'CASE WHEN COALESCE(deaths_total, 0) = 0 THEN kills '
                'ELSE kills::numeric / deaths_total END',
    'PvP-KD-Ratio': 'CASE WHEN COALESCE(deaths_pvp, 0) = 0 THEN pvp '
                    'ELSE pvp::numeric / deaths_pvp END',
    'Most Efficient Killers': 'kills_over_hour::numeric / (playtime_over_hour::numeric / 3600)',
    'Most Wasteful Pilots': 'crashes_over_hour::numeric / (playtime_over_hour::numeric / 3600)',
    'Playtime': 'playtime',
}

#: The rows a panel may rank: a zero metric leaves the player out of that panel.
_PANEL_GATE = {
    'Air Targets': 'kills_air > 0',
    'Ships': 'kills_ships > 0',
    'Air Defence': 'kills_sams > 0',
    'Ground Targets': 'kills_ground > 0',
    'KD-Ratio': 'kills > 0',
    'PvP-KD-Ratio': 'pvp > 0',
    'Most Efficient Killers': 'kills_over_hour > 0 AND playtime_over_hour > 0',
    'Most Wasteful Pilots': 'crashes_over_hour > 0 AND playtime_over_hour > 0',
    'Playtime': 'playtime > 0',
}


def _panel_branches() -> str:
    """One ``(SELECT … ORDER BY value DESC, name LIMIT %(limit)s)`` per panel, unioned.

    Each branch is parenthesised because a UNION ALL input may not carry its own ORDER BY/LIMIT
    otherwise, and each one truncates to the limit, so the statement returns at most
    ``len(PANELS) * limit`` rows.
    """
    return '\n        UNION ALL\n'.join(
        f"""(SELECT '{panel}' AS panel, discord_id, name, {_PANEL_VALUE[panel]} AS value
            FROM pilots
            WHERE {_PANEL_GATE[panel]}
            ORDER BY value DESC, name LIMIT %(limit)s)"""
        for panel in PANELS
    )


def _pilot_rows(predicate: str, server_name: str, flt: StatisticsFilter) -> str:
    """The body of the ``pilots`` CTE: one row per pilot, from either source.

    Against the per-pilot view the statement splits on the link: the unlinked half reads the view
    row for row, so two accounts of the same stored name stay two rows, and only the linked half
    aggregates, into one ``discord_id``. Against the raw sessions the group key is the pair's
    identity expression, so one account is one group whether or not it is linked.
    """
    source, where = _source(predicate, server_name)
    gate = _efficiency_gate(flt)
    if not narrows_nothing(predicate):
        return f"""
            SELECT max(p.discord_id) AS discord_id, max(COALESCE(p.name, 'Unknown')) AS name,
                   {_panel_columns(False, gate)}
            FROM {source}
            WHERE {' AND '.join(where)}
            GROUP BY CASE WHEN p.discord_id = '-1' THEN s.player_ucid
                          ELSE p.discord_id::text END
        """
    view_where = ' AND '.join(where)
    return f"""
            SELECT p.discord_id, COALESCE(p.name, 'Unknown') AS name, {_row_columns()}
            FROM {source}
            WHERE {view_where} AND p.discord_id = '-1'
            UNION ALL
            SELECT p.discord_id, max(COALESCE(p.name, 'Unknown')) AS name,
                   {_panel_columns(True, gate)}
            FROM {source}
            WHERE {view_where} AND p.discord_id <> '-1'
            GROUP BY p.discord_id
        """


async def fetch_panel_rows(pool, bot, server_name: str, flt: StatisticsFilter,
                           limit: int) -> list[dict]:
    """One statement for all nine panels, ranked and truncated by the database.

    The aggregate is computed once into a MATERIALIZED CTE and every panel ranks that CTE, so the
    rows returned are at most ``len(PANELS) * limit``, already in each panel's order. It runs in a
    transaction of its own that first sets the sort's memory, so ``SET LOCAL`` reverts when that
    transaction ends and never reaches the pooled connection or another statement on it.
    """
    predicate = flt.filter(bot)
    sql = f"""
        WITH pilots AS MATERIALIZED ({_pilot_rows(predicate, server_name, flt)})
        {_panel_branches()}
    """
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(_work_mem_statement())
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(sql, {'server_name': server_name, 'limit': limit})
                return await cursor.fetchall()


def panel_rows(rows: list[dict], kill_type: str) -> list[dict]:
    """One panel's rows as the statement returned them: no filtering and no re-ordering."""
    return [{'discord_id': row['discord_id'], 'name': row['name'], 'value': row['value']}
            for row in rows if row['panel'] == kill_type]


class HighscorePanelBase(report.GraphElement):
    """An element that ranks one panel of the single statement a render issues."""

    async def panel_rows(self, server_name: str, limit: int, flt: StatisticsFilter) -> list[dict]:
        """The ranked rows every panel of one render shares.

        The graph renders its elements concurrently, so the first panel to arrive creates the
        fetch and the others await that same task; a render issues one statement for all of them.
        The share is scoped to the figure, which is created per render and closed at its end, so a
        later render of the same report fetches again.
        """
        cache = getattr(self.env, 'highscore_panels', None)
        if cache is None or cache[0] is not self.env.figure:
            cache = (self.env.figure, {})
            setattr(self.env, 'highscore_panels', cache)
        tasks = cache[1]
        key = (server_name, flt.period, str(limit))
        task = tasks.get(key)
        if task is None:
            task = asyncio.create_task(fetch_panel_rows(self.apool, self.bot, server_name, flt, limit))
            tasks[key] = task
        return await task

    async def resolve_members(self, rows: list[dict]) -> dict[int, discord.Member]:
        """The members behind the rows' ids, timed into the report's member figure.

        The caches only: an id neither cache holds is left out of the result, never fetched over
        REST, and the caller then labels that row with its stored name. The lookup is charged to
        the report in ``finally``, so a failed one is still counted. A row without an id
        (``'-1'``) is never looked up.
        """
        with report_member_lookup(self.env):
            return await self.bot.get_members(
                (r['discord_id'] for r in rows if r['discord_id'] != '-1'), fetch=False)


class HighscorePlaytime(HighscorePanelBase):

    async def render(self, interaction: discord.Interaction, server_name: str, limit: int,
                     flt: StatisticsFilter, bar_labels: bool | None = True):
        # the playtime aggregate is the ninth branch of the panel statement, in hours of the player
        rows = panel_rows(await self.panel_rows(server_name, limit, flt), 'Playtime')
        if server_name:
            self.env.embed.description = utils.escape_string(server_name)
        self.env.embed.title = flt.format(self.env.bot) + self.env.embed.title

        labels = []
        values = []
        members = await self.resolve_members(rows)
        for row in rows:
            member = members.get(int(row['discord_id']))
            name = member.display_name if member else row['name']
            labels.insert(0, _escape_matplotlib_label(name))
            values.insert(0, row['value'] / 3600)

        num_bars = len(labels)
        self.axes.set_title('Longest Playtimes', color='white', fontsize=16)

        if num_bars > 0:
            fontsize = compute_font_size(num_bars)
            bar_height = max(0.75, 3 / num_bars)

            color_map = colormaps['viridis'].resampled(num_bars)
            colors = color_map(np.linspace(0, 1, num_bars))

            self.axes.barh(labels, values, color=colors, height=bar_height)
            self.axes.set_xlabel('hours', fontsize=fontsize)

            if bar_labels:
                for c in self.axes.containers:
                    self.axes.bar_label(c, fmt='%.1f h', label_type='edge', padding=2,
                                        fontsize=fontsize)
                self.axes.margins(x=0.1)
            self.axes.tick_params(axis='y', labelsize=fontsize)

        else:
            self.axes.set_xticks([])
            self.axes.set_yticks([])
            xlim = self.axes.get_xlim()
            ylim = self.axes.get_ylim()
            self.axes.text(
                (xlim[1] - xlim[0]) / 2 + xlim[0],  # Midpoint of x-axis
                (ylim[1] - ylim[0]) / 2 + ylim[0],  # Midpoint of y-axis
                'No data available.',
                ha='center', va='center', size=15
            )


class HighscoreElement(HighscorePanelBase):

    async def render(self, interaction: discord.Interaction, server_name: str, limit: int, kill_type: str,
                     flt: StatisticsFilter, bar_labels: bool | None = True):

        if flt is None:
            raise ValueError('Wrong period provided!')

        xlabels = {
            'Air Targets': 'kills',
            'Ships': 'kills',
            'Air Defence': 'kills',
            'Ground Targets': 'kills',
            'KD-Ratio': 'K/D-ratio',
            'PvP-KD-Ratio': 'K/D-ratio',
            'Most Efficient Killers': 'kills / h',
            'Most Wasteful Pilots': 'airframes wasted / h'
        }
        rows = panel_rows(await self.panel_rows(server_name, limit, flt), kill_type)

        labels = []
        values = []
        members = await self.resolve_members(rows)
        for row in rows:
            member = members.get(int(row['discord_id']))
            name = member.display_name if member else row['name']
            labels.insert(0, _escape_matplotlib_label(name))
            values.insert(0, row['value'])

        self.axes.set_title(kill_type, color='white', fontsize=16)
        self.axes.set_xlabel(xlabels[kill_type])
        if values and bar_labels:
            num_bars = len(labels)
            fontsize = compute_font_size(num_bars)
            bar_height = max(0.75, 3 / num_bars)

            color_map = colormaps['viridis'].resampled(num_bars)
            colors = color_map(np.linspace(0, 1, num_bars))

            self.axes.barh(labels, values, color=colors, label=kill_type, height=bar_height)
            for c in self.axes.containers:
                self.axes.bar_label(c, fmt='%.2f' if isinstance(values[0], Decimal) else '%d', label_type='edge',
                                    padding=2, fontsize=fontsize)
            self.axes.margins(x=0.125)
            scale = range(0, math.ceil(max(values) + 1), math.ceil(max(values) / 10))
            self.axes.tick_params(axis='y', labelsize=fontsize)
            self.axes.set_xticks(scale)
        else:
            self.axes.set_xticks([])
            self.axes.set_yticks([])
            xlim = self.axes.get_xlim()
            ylim = self.axes.get_ylim()
            self.axes.text(
                (xlim[1] - xlim[0]) / 2 + xlim[0],  # Midpoint of x-axis
                (ylim[1] - ylim[0]) / 2 + ylim[0],  # Midpoint of y-axis
                'No data available.',
                ha='center', va='center', size=15, rotation=45
            )
