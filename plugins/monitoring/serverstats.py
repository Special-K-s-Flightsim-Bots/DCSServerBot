import math
import matplotlib.dates as mdates
import numpy as np
import pandas as pd
import seaborn as sns
import warnings

from matplotlib.ticker import FixedLocator, MaxNLocator

from core import const, report, EmbedElement, utils
from plugins.userstats.filter import StatisticsFilter

from . import stats_read

# ignore pandas warnings (log scale et al.)
warnings.filterwarnings("ignore", category=UserWarning)

#: The most x tick labels a date chart draws, however many buckets it has.
MAX_DATE_TICKS = 10


class ServerUsage(report.EmbedElement):

    async def render(self, server_name: str | None, period: StatisticsFilter):

        rows = await stats_read.server_usage(
            self.apool, server_name=server_name, period_clause=period.filter(self.env.bot),
            server_filter=self.bot.filter['server_name'])

        servers = playtimes = players = members = ''
        for row in rows:
            servers += utils.escape_string(row['server_name'])[:30] + '\n'
            playtimes += '{:.0f}\n'.format(row['playtime'])
            players += '{:.0f}\n'.format(row['players'])
            members += '{:.0f}\n'.format(row['members'])

        if len(servers) > 0:
            if not server_name:
                self.add_field(name='Server', value=servers)
            self.add_field(name='Playtime (h)', value=playtimes)
            self.add_field(name='Unique Players', value=players)
            if server_name:
                self.add_field(name='Discord Members', value=members)


class TopTheatresPerServer(report.EmbedElement):

    async def render(self, server_name: str | None, period: StatisticsFilter):

        rows = await stats_read.top_theatres(
            self.apool, server_name=server_name, period_clause=period.filter(self.env.bot))

        theatres = playtimes = ''
        for row in rows:
            theatres += utils.escape_string(row['mission_theatre'])[:20] + '\n'
            playtimes += '{:.0f}\n'.format(row['playtime'])

        if len(theatres) > 0:
            self.add_field(name='TOP Theatre' if not server_name else f"TOP Theatres", value=theatres)
            self.add_field(name='Playtime (h)', value=playtimes)
            self.add_field(name='_ _', value='_ _')


class TopMissionPerServer(report.EmbedElement):

    async def render(self, server_name: str | None, period: StatisticsFilter, limit: int):

        rows = await stats_read.top_missions(
            self.apool, server_name=server_name, period_clause=period.filter(self.env.bot),
            limit=limit, mission_filter=self.bot.filter['mission_name'])

        missions = playtimes = ''
        for row in rows:
            missions += row['mission_name'][:20] + '\n'
            playtimes += '{:.0f}\n'.format(row['playtime'])

        if len(missions) > 0:
            self.add_field(name='TOP Mission' if not server_name else f"TOP {limit} Missions", value=missions)
            self.add_field(name='Playtime (h)', value=playtimes)
            self.add_field(name='_ _', value='_ _')


class TopModulesPerServer(report.EmbedElement):

    async def render(self, server_name: str | None, period: StatisticsFilter, limit: int):

        rows = await stats_read.top_modules(
            self.apool, server_name=server_name, period_clause=period.filter(self.env.bot),
            limit=limit)

        modules = playtimes = players = ''
        for row in rows:
            modules += row['slot'] + '\n'
            playtimes += '{:.0f}\n'.format(row['playtime'])
            players += '{:.0f} ({:.0f})\n'.format(row['players'], row['num_usage'])

        if len(modules) > 0:
            self.add_field(name=f"TOP {limit} Modules", value=modules)
            self.add_field(name='Playtime (h)', value=playtimes)
            self.add_field(name='Players (# uses)', value=players)


def tick_positions(count: int, max_ticks: int = MAX_DATE_TICKS) -> list[int]:
    """At most *max_ticks* evenly spaced bucket positions across *count* buckets."""
    if count <= 0:
        return []
    step = max(1, math.ceil(count / max_ticks))
    return list(range(0, count, step))


class UniqueUsers(report.GraphElement):

    async def render(self, server_name: str | None, period):

        grain = stats_read.unique_users_grain(period.period)
        data = await stats_read.unique_users(
            self.apool, server_name=server_name, period_clause=period.filter(self.env.bot),
            grain=grain)

        dates = [row['date'] for row in data]
        total_players = [row['total_players'] for row in data]
        new_players = [row['new_players'] for row in data]

        self.axes.set_title('Unique Players | {}'.format(
            period.format(self.env.bot).strip()), color='white', fontsize=25)
        if not dates:
            self.axes.text(0.5, 0.5, 'No data available.', ha='center', va='center', fontsize=15, color='white')
            self.axes.set_xticks([])
            self.axes.set_yticks([])
            return

        df = pd.DataFrame({
            'date': dates,
            'total_players': total_players,
            'new_players': new_players
        })
        moments = pd.to_datetime(df['date'])
        if grain == 'week':
            iso = moments.dt.isocalendar()
            df['label'] = (iso['year'].astype(str) + '-W' +
                           iso['week'].astype(int).astype(str).str.zfill(2))
        else:
            df['label'] = moments.dt.strftime('%a %m-%d')
        df['slot'] = range(len(df))

        total_bars = sns.barplot(x='slot', y='total_players', data=df, ax=self.axes, color='dodgerblue',
                                 label='Total Players', edgecolor='white')
        new_bars = sns.barplot(x='slot', y='new_players', data=df, ax=self.axes, color='orange',
                               label='New Players', edgecolor='white')

        self.axes.set_xlabel('')
        self.axes.set_ylabel('Players', color='white', fontsize=10)
        positions = tick_positions(len(df))
        self.axes.set_xticks(positions)
        self.axes.set_xticklabels([df['label'].iloc[i] for i in positions], rotation=45, ha='right',
                                  color='white')
        self.axes.tick_params(axis='x', colors='white')
        self.axes.tick_params(axis='y', colors='white')
        self.axes.legend(loc='upper right', facecolor='#303030', edgecolor='white', labelcolor='white')

        # Add annotations for total players above the bars
        for bar in total_bars.patches[:len(dates)]:
            height = bar.get_height()
            if height > 0:
                self.axes.text(bar.get_x() + bar.get_width() / 2, height,
                               int(height), ha='center', va='bottom', color='white',
                               fontsize=10, weight='bold')

        # Add annotations for new players inside the bars
        for bar in new_bars.patches[-len(dates):]:
            height = bar.get_height()
            if height > 0:
                self.axes.text(bar.get_x() + bar.get_width() / 2, height / 2,
                               int(height), ha='center', va='center', color='black',
                               fontsize=10, weight='bold')

        for spine in self.axes.spines.values():
            spine.set_color('white')

        self.axes.set_facecolor('#303030')
        self.axes.spines['top'].set_visible(False)
        self.axes.spines['right'].set_visible(False)


class UserRetention(report.GraphElement):

    async def render(self, server_name: str | None, period):
        grain = stats_read.unique_users_grain(period.period)
        data = await stats_read.user_retention(
            self.apool, server_name=server_name, period_clause=period.filter(self.env.bot),
            grain=grain)

        first_dates = [row['first_date'] for row in data]
        retained_users = [row['retained_users'] for row in data]
        new_users = [row['new_users'] for row in data]

        title = period.format(self.env.bot).strip()
        self.axes.set_title(f'Player Retention | {title}', color='white', fontsize=25)
        if (all(user_count == 0 for user_count in new_users) and
                all(user_count == 0 for user_count in retained_users)):
            self.axes.text(0.5, 0.5, f'No new players joined for {title}.', ha='center', va='center',
                           fontsize=15, color='white')
            self.axes.set_xticks([])
            self.axes.set_yticks([])
            return

        moments = pd.to_datetime(pd.Series(first_dates))
        if grain == 'week':
            iso = moments.dt.isocalendar()
            labels = (iso['year'].astype(str) + '-W' +
                      iso['week'].astype(int).astype(str).str.zfill(2)).tolist()
        else:
            labels = moments.dt.strftime('%a %m-%d').tolist()
        df = pd.DataFrame({
            'Retained Users': retained_users,
            'New Users': new_users
        })
        slots = range(len(df))

        bar1 = self.axes.bar(slots, df['New Users'], label='New Users', color='orange', edgecolor='white')
        bar2 = self.axes.bar(slots, df['Retained Users'], bottom=df['New Users'], label='Retained Users',
                             color='dodgerblue', edgecolor='white')

        self.axes.set_xlabel('', color='white', fontsize=10)
        self.axes.set_ylabel('Number of Users', color='white', fontsize=10)
        self.axes.tick_params(axis='x', colors='white', rotation=45)
        self.axes.tick_params(axis='y', colors='white')

        self.axes.set_facecolor('#303030')
        self.axes.spines['top'].set_visible(False)
        self.axes.spines['right'].set_visible(False)

        self.axes.set_xlim([-0.5, len(df) - 0.5])
        positions = tick_positions(len(df))
        self.axes.set_xticks(positions)
        self.axes.set_xticklabels([labels[i] for i in positions], rotation=45, ha='right')

        # Annotate the bars with counts, inside the bars with a black color
        for bar in bar1:
            height = bar.get_height()
            if height > 0:
                self.axes.annotate(f'{int(height)}',
                                   xy=(bar.get_x() + bar.get_width() / 2, bar.get_y() + height / 2),
                                   ha='center', va='center', color='black', fontsize=10, weight='bold')

        for bar in bar2:
            height = bar.get_height()
            bottom = bar.get_y()
            if height > 0:
                self.axes.annotate(f'{int(height)}',
                                   xy=(bar.get_x() + bar.get_width() / 2, bottom + height / 2),
                                   ha='center', va='center', color='black', fontsize=10, weight='bold')

        handles, labels = self.axes.get_legend_handles_labels()
        self.axes.legend(handles, ['New Users', 'Retained Users'], loc='upper right', fontsize=12)


class UserEngagement(report.GraphElement):
    """Players grouped by the number of days they were present in the window.

    ``stats_read.user_engagement`` bins the days-present axis by the window's span (single days up
    to 31 days, 7-day bins up to 180 days, 30-day bins beyond), so one bar is one bin and at most
    ``tick_positions``' ten labels are drawn on the axis.

    An open window (``all`` or no period) draws ONE total ``Players`` series and no
    New/Returning legend: every player was first seen inside all time, so the read's ``is_new``
    test (``first_seen >= window_start``, where ``window_start`` is the earliest session ever) is
    true for every player and the returning series is always empty. Only a bounded period keeps
    the stacked New/Returning split.
    """

    #: The most buckets that carry a per-bar value label; beyond it the numbers would collide.
    MAX_ANNOTATED_BUCKETS = 31

    @staticmethod
    def is_open_window(period) -> bool:
        """True when *period* selects the whole history (``all`` or no period)."""
        name = getattr(period, 'period', None)
        if isinstance(name, str):
            name = name.strip()
            if name.startswith('period:'):
                name = name[7:].strip()
        return name in (None, '', 'all')

    async def render(self, server_name: str | None, period):
        data = await stats_read.user_engagement(
            self.apool, server_name=server_name, period_clause=period.filter(self.env.bot))

        if not data:
            self.axes.set_title('No Data Available', color='white', fontsize=25)
            self.axes.text(0.5, 0.5, 'No data available for the selected server or interval.', ha='center', va='center',
                           fontsize=15, color='white')
            self.axes.set_xticks([])
            self.axes.set_yticks([])
            return

        labels = [str(row['days_present']) for row in data]
        new_player_count = [float(row['new_player_count'] or 0) for row in data]
        returning_player_count = [float(row['returning_player_count'] or 0) for row in data]
        total_player_count = [new + returning
                              for new, returning in zip(new_player_count, returning_player_count)]
        ends = [int(row['bucket_end']) if row.get('bucket_end') is not None
                else int(row['days_present']) for row in data]
        width = stats_read.engagement_bin_width(max(ends))
        open_window = self.is_open_window(period)

        self.axes.set_title('Player Engagement | {}'.format(
            period.format(self.env.bot).strip()), color='white', fontsize=25)

        slots = range(len(data))
        if open_window:
            total_bars = self.axes.bar(slots, total_player_count, label='Players',
                                       color='dodgerblue', edgecolor='white')
            new_bars = returning_bars = ()
        else:
            new_bars = self.axes.bar(slots, new_player_count, label='New Players', color='orange',
                                     edgecolor='white')
            returning_bars = self.axes.bar(slots, returning_player_count, bottom=new_player_count,
                                           label='Returning Players', color='dodgerblue',
                                           edgecolor='white')
            total_bars = ()

        self.axes.set_xlabel('Days present' if width <= 1 else f'Days present ({width}-day bins)',
                             color='white', fontsize=10)
        self.axes.set_ylabel('Players', color='white', fontsize=10)
        self.axes.set_xlim([-0.5, len(data) - 0.5])
        positions = tick_positions(len(data))
        self.axes.set_xticks(positions)
        self.axes.set_xticklabels([labels[i] for i in positions], rotation=45, ha='right',
                                  color='white')
        self.axes.tick_params(axis='x', colors='white')
        self.axes.tick_params(axis='y', colors='white')

        self.axes.set_facecolor('#303030')
        self.axes.spines['top'].set_visible(False)
        self.axes.spines['right'].set_visible(False)

        for spine in self.axes.spines.values():
            spine.set_color('white')

        if len(data) <= self.MAX_ANNOTATED_BUCKETS:
            if open_window:
                for bar in total_bars:
                    height = bar.get_height()
                    if height > 0:
                        self.axes.text(bar.get_x() + bar.get_width() / 2, height,
                                       int(height), ha='center', va='bottom', color='white',
                                       fontsize=10, weight='bold')
            else:
                for bar in new_bars:
                    height = bar.get_height()
                    if height > 0:
                        self.axes.text(bar.get_x() + bar.get_width() / 2, height / 2,
                                       int(height), ha='center', va='center', color='black',
                                       fontsize=10, weight='bold')
                for new_bar, returning_bar in zip(new_bars, returning_bars):
                    total_height = new_bar.get_height() + returning_bar.get_height()
                    if total_height > 0:
                        self.axes.text(new_bar.get_x() + new_bar.get_width() / 2, total_height,
                                       int(total_height), ha='center', va='bottom', color='white',
                                       fontsize=10, weight='bold')

        handles, legend_labels = self.axes.get_legend_handles_labels()
        self.axes.legend(handles, legend_labels, loc='upper right', fontsize=12)


class UsersPerDayTime(report.GraphElement):

    async def render(self, server_name: str | None, period):

        rows = await stats_read.users_per_day_time(
            self.apool, server_name=server_name, period_clause=period.filter(self.env.bot))

        values = np.zeros((24, 7))
        for row in rows:
            values[int(row['hour'])][int(row['weekday']) - 1] = row['players']

        sns.heatmap(values, cmap='viridis', cbar=False, annot=False,
                    yticklabels=[f'{i:02d}h' for i in range(24)],
                    xticklabels=[const.WEEKDAYS[i] for i in range(7)],
                    ax=self.axes)
        self.axes.invert_yaxis()
        self.axes.set_yticklabels(self.axes.get_yticklabels(), rotation=0)
        self.axes.set_title('Users per Day/Time (UTC) | {}'.format(
            period.format(self.env.bot).strip()), color='white', fontsize=25)


class UsersPerMissionTime(report.GraphElement):

    async def render(self, server_name: str | None, period):
        """
        Render a bar plot to visualize the number of average users per hour within a period.

        Parameters:
            server_name (str | None): The name of the server to filter data by.
            period (StatisticsFilter): The selected filter family, translated onto ``serverstats``.
        """
        title = period.format(self.env.bot).strip()
        clause = stats_read.mission_time_clause(period)
        if clause is None:
            self.axes.set_title('Average Users per Mission-Time', color='white', fontsize=25)
            self.axes.text(0.5, 0.5,
                           f'Not available for {title}: serverstats has no player dimension.',
                           ha='center', va='center', fontsize=15, color='white')
            self.axes.set_xticks([])
            self.axes.set_yticks([])
            return
        query_results = await stats_read.users_per_mission_time(
            self.apool, server_name=server_name, period_clause=clause)

        if query_results:
            df = pd.DataFrame.from_records(query_results)
        else:
            # Create an empty DataFrame with "time" and "users" columns if the query returned nothing
            df = pd.DataFrame(columns=['time', 'users'])

        all_hours = pd.DataFrame({'time': np.arange(0, 24)})  # Ensure "time" covers all hours in a day
        df['time'] = df.get('time', pd.Series(dtype=int))  # In case 'time' is missing, create an empty column
        df['users'] = df.get('users', pd.Series(dtype=float))  # Ensure 'users' column exists

        # Merge data with all possible hours (left join) and fill missing user counts with 0
        merged_df = pd.merge(all_hours, df, on='time', how='left')
        merged_df['users'] = merged_df['users'].astype(float).fillna(0)

        # Step 4: Create the bar plot
        barplot = sns.barplot(x='time', y='users', data=merged_df, ax=self.axes, color='dodgerblue')

        # Step 5: Customize plot appearance
        self.axes.set_title(
            'Average Users per Mission-Time | {}'.format(title),
            color='white',
            fontsize=25
        )
        self.axes.set_xlabel('')
        self.axes.set_ylabel('Average Users', color='white', fontsize=10)
        self.axes.set_xticks(range(24))
        self.axes.set_xticklabels([f"{hour:02d}h" for hour in range(24)], color='white')
        self.axes.tick_params(axis='y', colors='white')

        # Add annotations for the user-count above the bars
        for bar in barplot.patches:
            height = bar.get_height()
            if height > 0:
                self.axes.text(bar.get_x() + bar.get_width() / 2, height,
                               f'{height:.1f}', ha='center', va='bottom',
                               color='white', fontsize=10, weight='bold')

        # Adjust plot aesthetics (spines, background, etc.)
        for spine in self.axes.spines.values():
            spine.set_color('white')
        self.axes.set_facecolor('#303030')
        self.axes.spines['top'].set_visible(False)
        self.axes.spines['right'].set_visible(False)


class ServerLoadHeader(EmbedElement):
    async def render(self, node: str, server_name: str | None = None):
        self.env.embed.description = \
            f"Node: {node}" if not server_name else f"Server: {utils.escape_string(server_name)}"


class ServerLoad(report.PaintedPanels):
    """The load of one node as seven panels: two correlation pairs, memory, disk, network, ping,
    and the players/CPU scatter.

    The read is reindexed onto the minute the ``serverstats`` table is written on, so a minute the
    node did not write is a NaN: every line breaks there and the run is banded behind the break.
    A read spanning more than ``TARGET_POINTS`` minutes is then coarsened onto the smallest grid of
    ``SAMPLE_LADDER`` that fits, each bucket the MEAN of the samples in it — a bucket nobody wrote
    stays NaN, so a hole is still a break and a band. The read states disk in KB per minute
    (``SUM(read_bytes)/1024``) and network in bytes per second (``AVG(bytes_sent)``); the element
    converts the network figure and labels each in the unit it was converted to.

    Every time panel carries the same clock ticks, so a minute can be followed down the column.
    """

    #: The grid the ``serverstats`` table is written on: one row per minute.
    SAMPLE_FREQUENCY = '1min'

    #: The sampling grids the panels may coarsen to, in minutes, smallest first.
    SAMPLE_LADDER: tuple[int, ...] = (1, 2, 5, 10, 15, 30, 60, 120, 360, 720)

    #: The most points one panel is drawn from over the span of the read.
    TARGET_POINTS = 360

    #: The panels that carry the shared clock and its ``%H:%M`` ticks, by position. The seventh
    #: panel, players vs CPU, has players on its x axis and carries no time labels.
    CLOCK_PANELS: frozenset[int] = frozenset({0, 1, 2, 3, 4, 5})

    #: The tick intervals of the shared clock, in minutes, smallest first.
    CLOCK_LADDER: tuple[int, ...] = (1, 2, 5, 10, 15, 30, 60, 120, 180, 240, 360, 720,
                                     1440, 2880, 4320, 10080)

    #: The fewest and most clock ticks one time panel carries.
    MIN_TICKS = 4
    MAX_TICKS = 6

    #: ``(primary read column, panel title)`` per panel, in the order of the report's rows. This is
    #: the only place a panel's title is stated: ``paint_frame()`` reads both halves from here.
    PANELS: tuple[tuple[str, str], ...] = (
        ('users', 'CPU & Players'),
        ('users', 'FPS & Players'),
        ('mem_ram', 'Memory'),
        ('read', 'Disk'),
        ('sent', 'Network'),
        ('ping', 'Ping'),
        ('cpu', 'Players vs CPU'),
    )

    #: The column names of the read, in the frame's own vocabulary.
    COLUMNS: dict[str, str] = {
        'users': 'Players',
        'cpu': 'CPU',
        'mem_paged': 'Paged',
        'mem_ram': 'RAM',
        'read': 'Read',
        'write': 'Write',
        'sent': 'Sent',
        'recv': 'Recv',
        'fps': 'FPS',
        'ping': 'Latency',
    }

    #: One line colour per series, read column by read column.
    COLOURS: dict[str, str] = {
        'users': '#5aa2e0',
        'cpu': '#e5b567',
        'fps': '#4cc38a',
        'mem_ram': '#5aa2e0',
        'mem_paged': '#b07be0',
        'read': '#e08a5b',
        'write': '#e5b567',
        'sent': '#4cc38a',
        'recv': '#5aa2e0',
        'ping': '#e08a5b',
    }

    #: Panels whose values are whole counts: their y axis ticks are integers. The CPU axis is a
    #: percentage and is fitted by ``panel_correlation()`` itself, so it is not one of these.
    COUNT_PANELS: frozenset[str] = frozenset({'users'})

    #: The y axis unit of a single-axis panel, keyed by read column.
    YLABELS: dict[str, str] = {'mem_ram': 'MB', 'read': 'KB/min', 'sent': 'KB/s', 'ping': 'ms'}

    #: The panels that carry a second y axis, by panel position.
    TWIN_PANELS: frozenset[int] = frozenset({0, 1})

    #: The FPS floor a server view is read against when its config names none.
    DEFAULT_MIN_FPS = 30

    #: The fill alpha of the memory stack, lighter than the single-series fill.
    STACK_ALPHA = 0.50

    def __init__(self, env, rows: int, cols: int, params: list[dict], theme: str = 'dark',
                 wspace: float = 0.5, hspace: float = 0.5):
        super().__init__(env, rows, cols, params, theme=theme, wspace=wspace, hspace=hspace)
        #: The FPS floor of the report's server, ``None`` in a node view (no single server config).
        self.min_fps: float | None = None
        #: The sampling step of the current read, in minutes.
        self.resolution: int = self.SAMPLE_LADDER[0]
        self.env.embed.title = 'Server Load'

    async def render(self, node: str, period: StatisticsFilter, server_name: str | None = None):
        self.env.embed.title = f"Server Load ({(period.period or 'all').title()})"
        self.min_fps = self.minimum_fps(server_name)
        rows = await stats_read.server_load(
            self.apool, node=node, period_clause=period.filter(self.env.bot),
            server_name=server_name)
        self.resolution = self.sampling_step(rows)
        self.paint_figure()
        frame = self.series(rows)
        if frame is None:
            self.paint_empty()
            return
        self.numeric(frame)
        # the read averages bytes per second; the panel states kilobytes per second
        frame[self.COLUMNS['sent']] = frame[self.COLUMNS['sent']] / 1024.0
        frame[self.COLUMNS['recv']] = frame[self.COLUMNS['recv']] / 1024.0
        self.paint_frame(self.bucketed(frame))

    @classmethod
    def sampling_step(cls, rows: list[dict]) -> int:
        """The grid step in minutes for the span of *rows*, the smallest the ladder leaves.

        The span is the first to the last sample the read returned, never the requested period: a
        day holding four hours of data is gridded as those four hours.
        """
        if len(rows) < 2:
            return cls.SAMPLE_LADDER[0]
        moments = pd.to_datetime([row['time'] for row in rows])
        span = float((max(moments) - min(moments)) / pd.Timedelta(minutes=1))
        for step in cls.SAMPLE_LADDER:
            if span / step <= cls.TARGET_POINTS:
                return step
        return cls.SAMPLE_LADDER[-1]

    def bucketed(self, frame: pd.DataFrame) -> pd.DataFrame:
        """*frame* on the read's grid: the MEAN of each bucket, an empty bucket a NaN.

        Every column is a per-minute level or rate, so a mean keeps its unit; a bucket nobody
        wrote stays missing, so its line breaks and its band shows.
        """
        if self.resolution <= 1:
            return frame
        return frame.resample(f'{self.resolution}min', label='left', closed='left').mean(
            numeric_only=True)

    @property
    def resolution_label(self) -> str:
        """The grid as a panel title states it, empty on the one-minute grid."""
        if self.resolution <= 1:
            return ''
        if self.resolution % 60 == 0:
            return f'{self.resolution // 60} h mean'
        return f'{self.resolution} min mean'

    def numeric(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Every read column as a float, before any arithmetic is done on it.

        The driver hands PostgreSQL ``numeric`` back as ``Decimal``, which a division by a float
        refuses, and a missing average back as ``None``, which must stay a missing sample so its
        line breaks and its band shows. Both are stated here, once, for every column the panels
        divide or combine.
        """
        for name in self.COLUMNS.values():
            frame[name] = pd.to_numeric(frame[name], errors='coerce')
        return frame

    def minimum_fps(self, server_name: str | None) -> float | None:
        """The FPS floor the Monitoring plugin configured for *server_name*, or ``None``.

        A node view covers several servers, so there is no single configuration to read a
        reference from; the panel then draws no floor at all.
        """
        if not server_name:
            return None
        cogs = getattr(self.env.bot, 'cogs', None) or {}
        plugin = cogs.get('Monitoring')
        if plugin is None:
            return float(self.DEFAULT_MIN_FPS)
        servers = getattr(self.env.bot, 'servers', None) or {}
        config = plugin.get_config(servers.get(server_name)).get('thresholds', {}).get('FPS', {})
        return float(config.get('min', self.DEFAULT_MIN_FPS))

    def threshold(self, column: str) -> tuple[float, str] | None:
        """No single-axis panel is read against a configured threshold."""
        return None

    # ── the frame ──────────────────────────────────────────────────────────

    def paint_frame(self, frame: pd.DataFrame) -> None:
        """Paint the seven panels from the reindexed frame.

        Each panel's title and its primary series are the ones ``PANELS`` declares, read by
        position; the partner a correlation or flow panel compares against is stated here. A
        coarser grid than the minute states its resolution in the time panels' titles.
        """
        moments = frame.index
        values = {name: frame[name].to_numpy(dtype=float) for name in frame.columns}
        titles = [title if position not in self.CLOCK_PANELS or not self.resolution_label
                  else f'{title} ({self.resolution_label})'
                  for position, (_, title) in enumerate(self.PANELS)]
        columns = [column for column, _ in self.PANELS]
        primary = [values[self.COLUMNS[column]] for column in columns]

        self.panel_correlation(
            self.axes[0], moments, primary[0], values['CPU'], column=columns[0], title=titles[0],
            player_colour=self.COLOURS['users'], other_colour=self.COLOURS['cpu'],
            other_label='CPU %', note=f"avg {self.mean(values['CPU']):.1f}%"
            f"  ·  avg players {self.mean(values['Players']):.1f}"
            f"  ·  r = {self.correlation(values['Players'], values['CPU']):.2f}")
        self.panel_correlation(
            self.axes[1], moments, primary[1], values['FPS'], column=columns[1], title=titles[1],
            player_colour=self.COLOURS['users'], other_colour=self.COLOURS['fps'],
            other_label='FPS', note=f"avg {self.mean(values['FPS']):.1f} fps"
            f"  ·  avg players {self.mean(values['Players']):.1f}"
            f"  ·  r = {self.correlation(values['Players'], values['FPS']):.2f}",
            floor=self.min_fps)
        self.panel_memory(self.axes[2], moments, primary[2], values['Paged'],
                          column=columns[2], title=titles[2])
        self.panel_flow(
            self.axes[3], moments, column=columns[3], title=titles[3], unit='KB/min',
            primary=primary[3], primary_colour=self.COLOURS['read'], primary_name='Read',
            secondary=values['Write'], secondary_colour=self.COLOURS['write'],
            secondary_name='Write')
        self.panel_flow(
            self.axes[4], moments, column=columns[4], title=titles[4], unit='KB/s',
            primary=primary[4], primary_colour=self.COLOURS['sent'], primary_name='Sent',
            secondary=values['Recv'], secondary_colour=self.COLOURS['recv'],
            secondary_name='Recv')
        self.panel_ping(self.axes[5], moments, primary[5], column=columns[5], title=titles[5])
        self.panel_scatter(self.axes[6], primary[1], primary[6], column=columns[6],
                           title=titles[6])
        self.paint_clock(moments)

    def paint_clock(self, moments) -> None:
        """One clock on every time panel: the same instants, ``%H:%M``, no rotation.

        The seven panels are painted independently, so the ticks are computed once from the sampled
        span and stated on each time panel: a minute can be followed down the column.
        """
        palette = self.palette
        ticks = mdates.date2num(self.clock_ticks(moments))
        for position in sorted(self.CLOCK_PANELS):
            ax = self.axes[position]
            ax.xaxis.set_major_locator(FixedLocator(ticks))
            ax.xaxis.set_major_formatter(mdates.DateFormatter('%H:%M'))
            ax.tick_params(axis='x', colors=palette['muted'], labelsize=self.TICK_SIZE,
                           rotation=0)

    @classmethod
    def clock_ticks(cls, moments) -> list:
        """The instants the time panels tick at: one shared set, ``MIN_TICKS``..``MAX_TICKS``.

        The interval is the smallest of ``CLOCK_LADDER`` leaving at most ``MAX_TICKS`` ticks, so a
        window is read at a scale its own length suggests.
        """
        first, last = pd.Timestamp(moments[0]), pd.Timestamp(moments[-1])
        if first >= last:
            return [first]
        span = float((last - first) / pd.Timedelta(minutes=1))
        for step in cls.CLOCK_LADDER:
            count = int(span // step) + 1
            if count > cls.MAX_TICKS:
                continue
            if count >= cls.MIN_TICKS:
                return list(pd.date_range(first, last, freq=f'{step}min'))
            break
        return list(pd.date_range(first, last, periods=cls.MIN_TICKS + 1))

    def panel_correlation(self, ax, moments, players, other, *, column: str, title: str,
                          player_colour: str, other_colour: str, other_label: str, note: str,
                          floor: float | None = None) -> None:
        """Players on the left axis, the second series on a twin axis, one corner note.

        *floor* is drawn as the reference line of the second axis when it is known; a node view
        passes ``None``, so no line and no note about it are drawn.
        """
        palette = self.palette
        self.dress(ax, title, other_colour)
        self.line(ax, moments, players, player_colour)
        self.scale(ax, column, players)
        ax.set_ylabel('players', color=player_colour)
        ax.tick_params(colors=player_colour)

        right = self.twin(ax, other_colour)
        self.line(right, moments, other, other_colour, fill=False)
        # a reference above every sample must still lie inside the axes, so the floor is part of
        # the range the axis is fitted to
        top = max(self.peak(other), floor or 0.0) * 1.12
        right.set_ylim(0, top if top > 0 else 1.0)
        right.set_ylabel(other_label, color=other_colour)

        self.bands(ax, other, moments)
        self.note(ax, note)
        if floor is not None:
            right.axhline(floor, color=palette['muted'], linestyle='--',
                          lw=self.REFERENCE_WIDTH, zorder=1)
            right.annotate(f'min FPS {floor:.0f}', (0.006, floor),
                           xycoords=('axes fraction', 'data'), xytext=(0, 4),
                           textcoords='offset points', ha='left', va='bottom',
                           fontsize=self.NOTE_SIZE, color=palette['muted'], zorder=4)
        self.fit_time_span(ax, moments)
        self.fit_time_span(right, moments)

    @staticmethod
    def fit_time_span(ax, moments) -> None:
        """Hold the x axis on the sampled span.

        An axis whose values are all missing has no x extent to autoscale from, and an axis with a
        single sample autoscales to centuries of empty time — both leave the date locator walking a
        range nobody plotted. The span is the one the samples state, with the 5% margin autoscale
        would add.
        """
        first, last = moments[0], moments[-1]
        pad = pd.Timedelta(minutes=1) if first == last else (last - first) * 0.05
        ax.set_xlim(first - pad, last + pad)

    def panel_memory(self, ax, moments, ram, paged, *, column: str, title: str) -> None:
        """RAM and paged as one stack, with both top edges drawn."""
        palette = self.palette
        self.dress(ax, title, self.COLOURS[column])
        ax.stackplot(moments, ram, paged,
                     colors=[self.COLOURS['mem_ram'], self.COLOURS['mem_paged']],
                     alpha=self.STACK_ALPHA, zorder=2)
        ram_line, = ax.plot(moments, ram, color=self.COLOURS['mem_ram'], lw=self.LINE_WIDTH,
                            zorder=3)
        paged_line, = ax.plot(moments, ram + paged, color=self.COLOURS['mem_paged'],
                              lw=self.LINE_WIDTH, zorder=3)
        self.bands(ax, ram, moments)
        ax.set_ylim(0, self.ceiling(ram + paged, 1.12))
        ax.set_ylabel('MB', color=palette['muted'])
        ax.legend([ram_line, paged_line],
                  [f'RAM (max {self.peak(ram):.0f} MB)', f'Paged (max {self.peak(paged):.0f} MB)'],
                  loc='lower right', facecolor=palette['ax'], edgecolor=palette['grid'],
                  fontsize=12, labelcolor=palette['text'], framealpha=0.85)
        self.fit_time_span(ax, moments)

    def panel_flow(self, ax, moments, *, column: str, title: str, unit: str, primary,
                   primary_colour: str, primary_name: str, secondary, secondary_colour: str,
                   secondary_name: str) -> None:
        """A solid, filled primary series and a dashed, unfilled secondary one."""
        palette = self.palette
        self.dress(ax, title, primary_colour)
        self.line(ax, moments, primary, primary_colour)
        self.line(ax, moments, secondary, secondary_colour, fill=False, dashed=True)
        self.bands(ax, primary, moments)
        ax.set_ylim(0, self.ceiling(np.concatenate([primary, secondary]), 1.12))
        ax.set_ylabel(unit, color=palette['muted'])
        ax.legend([ax.lines[0], ax.lines[1]],
                  [f'{primary_name} (avg {self.mean(primary):.0f})',
                   f'{secondary_name} (avg {self.mean(secondary):.0f})'],
                  loc='upper right', facecolor=palette['ax'], edgecolor=palette['grid'],
                  fontsize=12, labelcolor=palette['text'], framealpha=0.85)
        self.reference(ax, column, moments, primary)
        self.fit_time_span(ax, moments)

    def panel_ping(self, ax, moments, ping, *, column: str, title: str) -> None:
        """Its own peak and mean beside the line; the clock is the shared one of every time panel."""
        palette = self.palette
        self.dress(ax, title, self.COLOURS[column])
        self.line(ax, moments, ping, self.COLOURS[column])
        self.bands(ax, ping, moments)
        self.scale(ax, column, ping)
        ax.set_ylabel('ms', color=palette['muted'])
        self.reference(ax, column, moments, ping)
        self.note(ax, f'avg {self.mean(ping):.1f} ms', row=0.83)
        self.fit_time_span(ax, moments)

    def panel_scatter(self, ax, players, cpu, *, column: str, title: str) -> None:
        """One dot per minute, a dashed least-squares line and the fit in the corner note."""
        palette = self.palette
        self.dress(ax, title, self.COLOURS[column], bottom=True)
        pair = np.isfinite(players) & np.isfinite(cpu)
        x, y = players[pair], cpu[pair]
        ax.scatter(x, y, s=42, color=self.COLOURS['cpu'], alpha=0.85,
                   edgecolor=palette['fig'], linewidth=0.7, zorder=3)
        slope, intercept = self.fit(x, y)
        if x.size >= 2 and np.ptp(x) > 0:
            line_x = np.linspace(float(x.min()), float(x.max()), 50)
            ax.plot(line_x, slope * line_x + intercept, color=palette['muted'],
                    linestyle='--', lw=self.REFERENCE_WIDTH, zorder=2)
        ax.set_xlabel('players', color=self.COLOURS['users'], fontsize=13)
        ax.set_ylabel('CPU %', color=self.COLOURS['cpu'], fontsize=13)
        ax.set_ylim(0, self.ceiling(y, 1.12))
        ax.set_xlim(0, self.ceiling(x, 1.06))
        ax.xaxis.set_major_locator(MaxNLocator(integer=True))
        self.note(ax, f'y = {slope:.2f} x + {intercept:.1f}  ·  r = '
                      f'{self.correlation(players, cpu):.2f}', row=0.06)

    # ── the empty state ────────────────────────────────────────────────────

    def paint_empty(self) -> None:
        """Every panel, twin axes included, says there is nothing to draw."""
        for position, ax in enumerate(self.axes):
            self.empty(ax)
            if position in self.TWIN_PANELS:
                self.empty(self.twin(ax, self.COLOURS['cpu' if position == 0 else 'fps']))

    # ── the numbers ────────────────────────────────────────────────────────

    @staticmethod
    def mean(values) -> float:
        """The mean of the finite samples, 0 for a series without one."""
        present = values[np.isfinite(values)]
        return float(present.mean()) if present.size else 0.0

    @staticmethod
    def peak(values) -> float:
        """The largest finite sample, 0 for a series without one."""
        present = values[np.isfinite(values)]
        return float(present.max()) if present.size else 0.0

    @classmethod
    def ceiling(cls, values, margin: float) -> float:
        """A 0-floored y range top holding the peak with *margin*, 1.0 for an all-zero series."""
        top = cls.peak(values) * margin
        return top if top > 0 else 1.0

    @staticmethod
    def correlation(left, right) -> float:
        """The Pearson coefficient of the finite pairs, 0 where it cannot be taken."""
        pair = np.isfinite(left) & np.isfinite(right)
        if pair.sum() < 2:
            return 0.0
        a, b = left[pair], right[pair]
        if np.ptp(a) == 0 or np.ptp(b) == 0:
            return 0.0
        return float(np.corrcoef(a, b)[0, 1])

    @staticmethod
    def fit(x, y) -> tuple[float, float]:
        """The least-squares slope and intercept, a flat line for a series that cannot be fitted."""
        if x.size < 2 or np.ptp(x) == 0:
            return 0.0, float(y.mean()) if y.size else 0.0
        slope, intercept = np.polyfit(x, y, 1)
        return float(slope), float(intercept)

