import pandas as pd

from typing import cast

from core import report

from ..monitoring import stats_read


class NodeStats(report.MultiGraphElement):
    """One panel per measured series.

    No panel carries a second axis, so no panel mixes two units. The frame is reindexed onto the
    sampling grid, so a minute the node did not write is a NaN and the line breaks there instead of
    being drawn straight across the gap.
    """

    #: The grid the ``nodestats`` table is written on: one row per minute.
    SAMPLE_FREQUENCY = '1min'

    #: ``(read column, panel title)`` per panel, in the order the report declares its rows.
    PANELS: tuple[tuple[str, str], ...] = (
        ('pool_available', 'Pool: available connections'),
        ('requests_queued', 'Queued requests'),
        ('requests_wait_ms', 'Wait for a connection (ms)'),
        ('dcs_queue', 'DCS queue'),
        ('asyncio_queue', 'Live asyncio tasks'),
    )

    #: The column names of the read, in the frame's own vocabulary.
    COLUMNS: dict[str, str] = {
        'pool_available': 'Available',
        'requests_queued': 'Queued Requests',
        'requests_wait_ms': 'Wait-time (ms)',
        'dcs_queue': 'DCS-Queue',
        'asyncio_queue': 'asyncio-Queue',
    }

    async def render(self, node: str, period: str):
        rows = await stats_read.node_stats(self.apool, node=node, period=period)
        series = self.series(rows)
        panels = list(zip(self.axes, self.PANELS))
        for position, (ax, (column, title)) in enumerate(panels):
            if series is None:
                self.empty(ax)
                continue
            label = self.COLUMNS[column]
            if position == len(panels) - 1:
                series.plot(ax=ax, y=[label], title=title, grid=True, legend=False)
            else:
                series.plot(ax=ax, y=[label], title=title, grid=True, legend=False, xticks=[],
                            xlabel='')
            if column == 'dcs_queue':
                ax.set_ylabel('threads')
        if series is not None:
            # the pool panel keeps the configured maximum as its ceiling, so the headroom is readable
            self.axes[0].set_ylim(0, self.apool.max_size)

    @classmethod
    def series(cls, rows: list[dict]) -> pd.DataFrame | None:
        """The read's rows on the sampling grid; a minute with no row is a NaN, never an average."""
        if not rows:
            return None
        frame: pd.DataFrame = pd.DataFrame(rows).rename(columns=cls.COLUMNS)
        frame['time'] = pd.to_datetime(frame['time'])
        indexed = frame.set_index('time').sort_index()
        # a duplicate minute would make the reindex ambiguous; the newest write is the sample
        samples = cast(pd.DataFrame, indexed.loc[~indexed.index.duplicated(keep='last')])
        grid = pd.date_range(samples.index.min(), samples.index.max(), freq=cls.SAMPLE_FREQUENCY)
        return samples.reindex(grid)

    @staticmethod
    def empty(ax) -> None:
        """A panel with nothing to draw says so."""
        ax.bar([], [])
        ax.set_xticks([])
        ax.set_yticks([])
        ax.text(0, 0, 'No data available.', ha='center', va='center', size=20)
