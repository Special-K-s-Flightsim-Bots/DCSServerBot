from core import report

from ..monitoring import stats_read


class NodeStats(report.PaintedPanels):
    """One panel per measured series of a node, each in its own colour on the report's theme.

    The read is reindexed onto the grid the ``nodestats`` table is written on, so a minute the node
    did not write is a NaN: the line breaks there and the run is banded behind the break.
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

    #: One line colour per panel, read column by read column. Same in both themes.
    COLOURS: dict[str, str] = {
        'pool_available': '#4cc38a',
        'requests_queued': '#e5b567',
        'requests_wait_ms': '#e08a5b',
        'dcs_queue': '#5aa2e0',
        'asyncio_queue': '#b07be0',
    }

    #: Panels whose values are whole counts: their y axis ticks are integers, never fractions.
    COUNT_PANELS: frozenset[str] = frozenset({'requests_queued', 'dcs_queue', 'asyncio_queue'})

    #: The queue length is a thread count, so that panel names its unit.
    YLABELS: dict[str, str] = {'dcs_queue': 'threads'}

    async def render(self, node: str, period: str):
        rows = await stats_read.node_stats(self.apool, node=node, period=period)
        self.paint(self.series(rows))

    def threshold(self, column: str) -> tuple[float, str] | None:
        """The value a panel is read against and its note, or ``None`` where no threshold exists."""
        if column == 'pool_available':
            return self.apool.max_size, f'max {self.apool.max_size}'
        if column == 'requests_wait_ms':
            return 500, '>500 ms hurts'
        return None
