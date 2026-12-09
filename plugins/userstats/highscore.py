import asyncio
import discord
import math
import numpy as np

from core import report, utils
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

#: Flight seconds a session (raw) or an aggregate row (view) must reach to count towards the
#: efficiency panels.
EFFICIENCY_MIN_SECONDS = 3600

#: Seconds of one raw session, counting an open session up to now.
_HOP_SECONDS = "EXTRACT(EPOCH FROM (COALESCE(s.hop_off, NOW() AT TIME ZONE 'UTC') - s.hop_on))"

#: Kill columns shared by every panel, independent of where the sessions were aggregated.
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


def narrows_nothing(predicate: str) -> bool:
    """True when a filter predicate keeps every row.

    ``mv_statistics`` aggregates away ``hop_on``/``hop_off``, the mission and the theatre, so a
    predicate that narrows by time or by mission cannot be expressed against it: only a filter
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


def _source(predicate: str, server_name: str) -> tuple[str, list[str]]:
    """The FROM clause and the WHERE conditions for one period."""
    if narrows_nothing(predicate):
        source = 'mv_statistics s JOIN players p ON p.ucid = s.player_ucid'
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


async def fetch_panel_rows(pool, bot, server_name: str, flt: StatisticsFilter) -> list[dict]:
    """One statement for all eight panels: the per-player aggregates they each rank.

    The rows are not limited here; every panel ranks and truncates the same result.
    """
    predicate = flt.filter(bot)
    source, where = _source(predicate, server_name)
    columns = _panel_columns(narrows_nothing(predicate), _efficiency_gate(flt))
    sql = f"""
        SELECT p.discord_id, COALESCE(p.name, 'Unknown') AS name, {columns}
        FROM {source}
        WHERE {' AND '.join(where)}
        GROUP BY 1, 2
    """
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(sql, {'server_name': server_name})
            return await cursor.fetchall()


def panel_value(kill_type: str, row: dict):
    """The panel's metric for one player, or None when the panel cannot rank him.

    The arithmetic is the one the per-panel statements used to run in SQL; ``None`` marks a
    metric that has no value (no flight time to divide by).
    """
    if kill_type == 'Air Targets':
        return row['kills_air']
    elif kill_type == 'Ships':
        return row['kills_ships']
    elif kill_type == 'Air Defence':
        return row['kills_sams']
    elif kill_type == 'Ground Targets':
        return row['kills_ground']
    elif kill_type == 'KD-Ratio':
        deaths = row['deaths_total'] or 0
        if deaths == 0:
            return row['kills']
        return Decimal(row['kills']) / Decimal(deaths)
    elif kill_type == 'PvP-KD-Ratio':
        deaths = row['deaths_pvp'] or 0
        if deaths == 0:
            return row['pvp']
        return Decimal(row['pvp']) / Decimal(deaths)
    elif kill_type == 'Most Efficient Killers':
        seconds = row['playtime_over_hour'] or 0
        if not seconds:
            return None
        return Decimal(row['kills_over_hour'] or 0) / (Decimal(seconds) / 3600)
    elif kill_type == 'Most Wasteful Pilots':
        seconds = row['playtime_over_hour'] or 0
        if not seconds:
            return None
        return Decimal(row['crashes_over_hour'] or 0) / (Decimal(seconds) / 3600)
    raise KeyError(kill_type)


def rank(rows: list[dict], kill_type: str, limit: int) -> list[dict]:
    """One panel's ranking: metrics above zero, highest first, at most *limit* players."""
    ranked = []
    for row in rows:
        value = panel_value(kill_type, row)
        if value is None or value <= 0:
            continue
        ranked.append({'discord_id': row['discord_id'], 'name': row['name'], 'value': value})
    # equal metrics rank by name so that the panel does not reshuffle between two renders
    ranked.sort(key=lambda r: r['name'])
    ranked.sort(key=lambda r: r['value'], reverse=True)
    return ranked[:limit]


class HighscorePlaytime(report.GraphElement):

    async def render(self, interaction: discord.Interaction, server_name: str, limit: int,
                     flt: StatisticsFilter, bar_labels: bool | None = True):
        predicate = flt.filter(self.env.bot)
        if narrows_nothing(predicate):
            # the view carries the aggregated playtime per player, slot, side and tail number
            source = 'mv_statistics s JOIN players p ON p.ucid = s.player_ucid'
            playtime = 'SUM(s.playtime)'
        else:
            source = 'players p, statistics s, missions m'
            playtime = f'ROUND(SUM({_HOP_SECONDS}))'
        _, where = _source(predicate, server_name)
        sql = f"""
            SELECT p.discord_id, COALESCE(p.name, 'Unknown') AS name, {playtime} AS playtime
            FROM {source}
            WHERE {' AND '.join(where)}
            GROUP BY 1, 2 ORDER BY 3 DESC LIMIT {limit}
        """
        if server_name:
            self.env.embed.description = utils.escape_string(server_name)
        self.env.embed.title = flt.format(self.env.bot) + self.env.embed.title

        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                labels = []
                values = []
                await cursor.execute(sql, {"server_name": server_name})
                rows = await cursor.fetchall()
                members = await self.bot.get_members(r['discord_id'] for r in rows if r['discord_id'] != '-1')
                for row in rows:
                    member = members.get(int(row['discord_id']))
                    name = member.display_name if member else row['name']
                    labels.insert(0, _escape_matplotlib_label(name))
                    values.insert(0, row['playtime'] / 3600)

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


class HighscoreElement(report.GraphElement):

    async def panel_rows(self, server_name: str, limit: int, flt: StatisticsFilter) -> list[dict]:
        """The aggregates every panel of one render shares.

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
            task = asyncio.create_task(fetch_panel_rows(self.apool, self.bot, server_name, flt))
            tasks[key] = task
        return await task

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
        rows = rank(await self.panel_rows(server_name, limit, flt), kill_type, limit)

        labels = []
        values = []
        members = await self.bot.get_members(r['discord_id'] for r in rows if r['discord_id'] != '-1')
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
