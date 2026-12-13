import numpy as np
import pandas as pd

from matplotlib.colors import to_rgba

from core import report

from ..monitoring import stats_read


class NodeStats(report.PaintedPanels):
    """One panel per measured series of a node, each in its own colour on the report's theme.

    The pool panel draws one line per database pool present in the window, with a legend and each
    pool's measured ceiling; the other four panels draw one line each.

    The read is reindexed onto the grid the ``nodestats`` table is written on, so a minute the node
    did not write is a NaN: the line breaks there and the run is banded behind the break.

    The pool palette is the Okabe-Ito colourblind-safe set, paired one-to-one with four distinct
    linestyles, so two pools stay separable with no colour perception at all. Both encodings are
    chosen for colour-vision deficiency, not for decoration: do not swap the set out for a
    "nicer" palette, and do not drop the patterns that accompany it.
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
        'pool_available': '#0072B2',
        'requests_queued': '#e5b567',
        'requests_wait_ms': '#e08a5b',
        'dcs_queue': '#5aa2e0',
        'asyncio_queue': '#b07be0',
    }

    #: The pool palette's order: colour *i* and linestyle *i* always describe the same pool.
    POOL_ORDER: tuple[str, ...] = ('AsyncPool', 'SyncPool', 'ClusterPool', 'WebServicePool')

    #: One colourblind-safe colour per database pool, Okabe-Ito, in :data:`POOL_ORDER`.
    POOL_COLOURS: dict[str, str] = {
        'AsyncPool': '#0072B2',       # blue
        'SyncPool': '#E69F00',        # orange
        'ClusterPool': '#009E73',     # green
        'WebServicePool': '#D55E00',  # vermillion
    }

    #: One linestyle per pool, in :data:`POOL_ORDER`: solid, dashed, dash-dot, dotted. Two pools
    #: stay apart on pattern alone, which is what carries the panel for a colourblind reader.
    POOL_STYLES: tuple[str, ...] = ('-', '--', '-.', ':')

    #: The colours a pool absent from :data:`POOL_COLOURS` cycles, so a future pool is drawn. The
    #: dict's own order is :data:`POOL_ORDER`, so colour *i* and linestyle *i* stay paired.
    POOL_CYCLE: tuple[str, ...] = tuple(POOL_COLOURS.values())

    #: The share of the data range kept above the highest line for the legend block.
    HEADROOM = 0.20

    #: One further share of the range per legend row, on top of :data:`HEADROOM`.
    LEGEND_ROW_RESERVE = 0.10

    #: The smallest legend font the block may be set at before it is allowed to crowd the lines.
    LEGEND_FLOOR = 9

    #: The gap, in axes fraction, kept between the legend's lower edge and the highest line.
    LEGEND_GAP = 0.01

    #: The share of the constructed panel's height the saved panel may keep: the figure is
    #: re-fitted to its content before it is saved, so the legend block — fixed in points — grows as
    #: a share of the panel. The reserve is computed against that shorter panel.
    LEGEND_SHRINK = 0.75

    #: The most the y range may grow above the peak in order to seat the legend inside the axes.
    LEGEND_SQUASH = 3.0

    #: How often the legend is measured and the range grown before the font is stepped down.
    LEGEND_PASSES = 4

    #: The ink of a pool's ``max N seen`` reference: muted, and translucent enough to read as a
    #: reference rather than as a fifth pool line.
    REFERENCE_ALPHA = 0.45

    #: Panels whose values are whole counts: their y axis ticks are integers, never fractions.
    COUNT_PANELS: frozenset[str] = frozenset({'requests_queued', 'dcs_queue', 'asyncio_queue'})

    #: The queue length is a thread count, so that panel names its unit.
    YLABELS: dict[str, str] = {'dcs_queue': 'threads'}

    async def render(self, node: str, period: str):
        rows = await stats_read.node_stats(self.apool, node=node, period=period)
        pool_rows = await stats_read.node_stats_by_pool(self.apool, node=node, period=period)
        self.paint_pools(self.series(rows), self.pool_series(pool_rows))

    def paint_pools(self, series: pd.DataFrame | None,
                    pools: dict[str, pd.DataFrame] | None) -> None:
        """Paint the five panels: one line per pool on the pool panel, one line on every other."""
        self.paint_figure()
        panels = list(zip(self.axes, self.PANELS))
        for position, (ax, (column, title)) in enumerate(panels):
            bottom = position == len(panels) - 1
            if column == 'pool_available':
                if pools:
                    self.pool_panel(ax, pools, title, bottom=bottom)
                elif series is not None:
                    self.panel(ax, series, column, title, bottom=bottom)
                else:
                    self.empty(ax)
                continue
            if series is None:
                self.empty(ax)
                continue
            self.panel(ax, series, column, title, bottom=bottom)

    @classmethod
    def pool_series(cls, rows: list[dict]) -> dict[str, pd.DataFrame] | None:
        """One availability series per pool, each on the sampling grid, or ``None`` with no rows."""
        if not rows:
            return None
        names = sorted({row['pool'] for row in rows})
        pools: dict[str, pd.DataFrame] = {}
        for name in names:
            frame = cls.series([row for row in rows if row['pool'] == name])
            if frame is not None:
                pools[name] = frame
        return pools or None

    def pool_slot(self, name: str, index: int) -> int:
        """The palette position a pool is drawn in: its own slot, or the enumeration's if unknown."""
        if name in self.POOL_ORDER:
            return self.POOL_ORDER.index(name)
        return index % len(self.POOL_ORDER)

    def pool_colour(self, name: str, index: int) -> str:
        """The pool's stable colour; an unnamed pool cycles the palette so it is never dropped."""
        return self.POOL_CYCLE[self.pool_slot(name, index)]

    def pool_style(self, name: str, index: int) -> str:
        """The pool's own pattern, always the one paired with :meth:`pool_colour`'s slot."""
        return self.POOL_STYLES[self.pool_slot(name, index) % len(self.POOL_STYLES)]

    def pool_panel(self, ax, pools: dict[str, pd.DataFrame], title: str, *, bottom: bool) -> None:
        """One line per pool, each with its measured ceiling noted, and a legend that cannot wrap."""
        self.dress(ax, title, self.COLOURS['pool_available'], bottom=bottom)
        lines: list = []
        names: list[str] = []
        peak = 0.0
        for index, (name, frame) in enumerate(pools.items()):
            colour = self.pool_colour(name, index)
            style = self.pool_style(name, index)
            moments = frame.index
            values = frame[self.COLUMNS['pool_available']].to_numpy(dtype=float)
            self.pool_line(ax, moments, values, colour, style)
            self.bands(ax, values, moments)
            present = values[np.isfinite(values)]
            seen = float(present.max()) if present.size else 0.0
            peak = max(peak, seen)
            if present.size:
                self.pool_reference(ax, moments, seen)
            lines.append(ax.lines[-1])
            names.append(name)
        # one row for up to three pools, a 2x2 block for four or more: no row holds a single entry
        columns = len(lines) if len(lines) < 4 else 2
        self.scale_pool(ax, peak, rows=-(-len(lines) // columns))
        self.pool_legend(ax, lines, names, peak, columns=columns)

    def pool_line(self, ax, moments, values, colour: str, style: str) -> None:
        """One pool's series in its own colour AND its own pattern, with the area fill beneath."""
        ax.plot(moments, values, color=colour, lw=self.LINE_WIDTH, linestyle=style, zorder=3,
                solid_joinstyle='round')
        ax.fill_between(moments, values, 0, color=colour, alpha=self.FILL_ALPHA[self.theme],
                        linewidth=0, zorder=2)

    def pool_reference(self, ax, moments, value: float) -> None:
        """A dotted, muted, translucent ceiling at the pool's observed maximum.

        It is a reference, never a pool line: the muted ink and the low alpha are what keep it from
        being read as a fifth series, whatever pattern it carries.
        """
        ink = to_rgba(self.palette['muted'], self.REFERENCE_ALPHA)
        ax.hlines(value, moments[0], moments[-1], colors=[ink], linestyles=':',
                  linewidths=self.REFERENCE_WIDTH, zorder=1)
        ax.annotate(f'max {self.number(value)} seen', (0.995, value),
                    xycoords=('axes fraction', 'data'), ha='right', va='bottom',
                    textcoords='offset points', xytext=(0, 4),
                    fontsize=self.NOTE_SIZE, color=ink, zorder=5)

    def scale_pool(self, ax, peak: float, rows: int) -> None:
        """A zero-floored y range that keeps room above the highest line for the legend's rows."""
        reserve = max(self.HEADROOM, self.LEGEND_ROW_RESERVE * rows)
        top = peak * (1 + reserve) if peak > 0 else 1.0
        ax.set_ylim(0, top if top > 0 else 1.0)

    def pool_legend(self, ax, handles: list, names: list[str], peak: float, *,
                    columns: int) -> None:
        """An unframed, tick-sized legend in the upper left: a block that never leaves an orphan.

        ``ncol=2`` for four or more pools is a 2x2 block, so no row holds a single entry. The block
        is measured on the drawn canvas and the panel's range grown until it sits above the highest
        line; if that would need the range crushed, the font steps down to :data:`LEGEND_FLOOR`
        first, and the block stays inside the axes either way.
        """
        if not handles:
            return
        for size, squash in ((self.TICK_SIZE, self.LEGEND_SQUASH),
                             (self.LEGEND_FLOOR, float('inf'))):
            legend = self.draw_legend(ax, handles, names, size, columns)
            if self.seat_legend(ax, legend, peak, squash):
                return
            legend.remove()
        # no range seats a block this tall in a panel this short: the named lines matter more
        self.draw_legend(ax, handles, names, self.LEGEND_FLOOR, columns)

    def draw_legend(self, ax, handles: list, names: list[str], size: int, columns: int):
        """The unframed, muted, tick-labelled block, in *columns* columns at *size* points."""
        legend = ax.legend(handles, names, loc='upper left', frameon=False, fontsize=size,
                           handlelength=2.4, ncol=columns, labelspacing=0.25, borderpad=0.2,
                           labelcolor=self.palette['muted'], borderaxespad=0.3,
                           handletextpad=0.8, columnspacing=2.0)
        legend.set_zorder(6)
        return legend

    def seat_legend(self, ax, legend, peak: float, squash: float) -> bool:
        """Grow the panel's top until the legend block sits inside the axes above the highest line.

        Returns whether it does; ``False`` means the block needs a smaller font than the one it is
        drawn at, because seating it would need the range grown past *squash* times the peak.
        """
        figure = ax.get_figure()
        for _ in range(self.LEGEND_PASSES):
            figure.canvas.draw()
            box = legend.get_window_extent().transformed(ax.transAxes.inverted())
            # the band the block will cover in the SAVED panel: its own height, grown by the shrink
            # the tight-bbox pass applies, anchored at the edge it is drawn against
            blocked = (box.y1 - box.y0) / self.LEGEND_SHRINK + self.LEGEND_GAP
            clear = box.y1 - blocked
            if box.y1 > 1.0 or clear <= 0:
                return False
            top = ax.get_ylim()[1]
            if peak <= 0:
                return True
            if top * clear >= peak:
                return True
            wanted = peak / clear
            if wanted > peak * squash:
                return False
            ax.set_ylim(0, max(top, wanted))
        return False

    def threshold(self, column: str) -> tuple[float, str] | None:
        """The value a panel is read against and its note, or ``None`` where no threshold exists.

        The pool panel carries its per-pool measured ceilings instead, so it has no single one.
        """
        if column == 'requests_wait_ms':
            return 500, '>500 ms hurts'
        return None
