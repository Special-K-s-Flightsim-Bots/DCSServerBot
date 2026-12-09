"""The paint layer of a panel figure: palette, panel dressing, gaps, scale, notes, empty state.

Everything here is generic figure paint. The vocabulary is the element's: the panels it declares,
the columns it reads, the colours it draws and the thresholds it judges values against. Nothing in
this module knows a table, a plugin or a column name.
"""
from __future__ import annotations

from abc import abstractmethod
from typing import cast

import numpy as np
import pandas as pd

from matplotlib.ticker import MaxNLocator

from .elements import MultiGraphElement

__all__ = ['PaintedPanels']


class PaintedPanels(MultiGraphElement):
    """The panel paint shared by every figure drawn from a sampled time series.

    A subclass declares ``PANELS`` (``(read column, title)`` in the order of its axes), ``COLUMNS``
    (the frame's own column names), ``COLOURS`` (one line colour per read column), ``COUNT_PANELS``
    (the panels whose ticks are integers), ``YLABELS`` (a unit per panel that carries one) and
    ``threshold()``; this class draws them.

    No panel carries a second axis, so no panel mixes two units. The frame is reindexed onto the
    sampling grid, so a sample the producer did not write is a NaN: the line breaks there, and the
    run of missing samples is banded behind the break so the gap stays visible on a flat panel.
    """

    #: ``(read column, panel title)`` per panel, in the order the figure's axes are laid out.
    PANELS: tuple[tuple[str, str], ...] = ()

    #: The column names of the read, in the frame's own vocabulary, keyed by read column.
    COLUMNS: dict[str, str] = {}

    #: One line colour per panel, keyed by read column.
    COLOURS: dict[str, str] = {}

    #: Panels whose values are whole counts: their y axis ticks are integers, never fractions.
    COUNT_PANELS: frozenset[str] = frozenset()

    #: The y axis unit of a panel, keyed by read column. A panel absent here carries no ylabel.
    YLABELS: dict[str, str] = {}

    #: The grid a producer is expected to write on; a report whose producer writes on another
    #: grid declares its own.
    SAMPLE_FREQUENCY: str = '1min'

    #: Background, axes, grid, text and muted ink per theme.
    PALETTES: dict[str, dict[str, str]] = {
        'dark': {'fig': '#0e1114', 'ax': '#12161a', 'grid': '#242b31', 'text': '#c9d3dc',
                 'muted': '#7d8892'},
        'light': {'fig': '#ffffff', 'ax': '#ffffff', 'grid': '#dfe4e9', 'text': '#2b3138',
                  'muted': '#6b757e'},
    }

    #: The palette a figure gets when its ``theme`` param is absent or names no palette.
    DEFAULT_THEME = 'dark'

    #: Area fill under the line, heavier on the dark background.
    FILL_ALPHA: dict[str, float] = {'dark': 0.22, 'light': 0.16}

    LINE_WIDTH = 2.3
    GRID_WIDTH = 0.9
    REFERENCE_WIDTH = 1.0
    BAND_ALPHA = 0.10
    TITLE_SIZE = 15
    NOTE_SIZE = 11
    TICK_SIZE = 12

    def __init__(self, env, rows: int, cols: int, params: list[dict], theme: str = DEFAULT_THEME,
                 wspace: float = 0.5, hspace: float = 0.5):
        super().__init__(env, rows, cols, params, wspace=wspace, hspace=hspace)
        self.theme = self.theme_for(theme)

    @property
    def palette(self) -> dict[str, str]:
        """The ink of the figure's theme."""
        return self.PALETTES[self.theme]

    @classmethod
    def theme_for(cls, theme: str | None) -> str:
        """The palette name for *theme*; an unknown one is the default, never an error."""
        return theme if theme in cls.PALETTES else cls.DEFAULT_THEME

    def paint(self, series: pd.DataFrame | None) -> None:
        """Paint every declared panel: each one's series, or the empty state when there is none."""
        self.paint_figure()
        panels = list(zip(self.axes, self.PANELS))
        for position, (ax, (column, title)) in enumerate(panels):
            if series is None:
                self.empty(ax)
                continue
            self.panel(ax, series, column, title, bottom=position == len(panels) - 1)

    def paint_figure(self) -> None:
        """Paint the figure in the theme's background, edge to edge."""
        figure = self.env.figure
        if figure is None:
            return
        figure.set_facecolor(self.palette['fig'])
        figure.patch.set_facecolor(self.palette['fig'])

    def panel(self, ax, series: pd.DataFrame, column: str, title: str, *, bottom: bool) -> None:
        """Dress one panel and draw its series, area fill, reference or peak note and gap bands."""
        palette = self.palette
        colour = self.COLOURS[column]
        moments = series.index
        values = series[self.COLUMNS[column]].to_numpy(dtype=float)

        self.dress(ax, title, colour, bottom=bottom)
        self.line(ax, moments, values, colour)
        self.bands(ax, values, moments)
        self.reference(ax, column, moments, values)

        # the range starts at 0 and reaches past the peak, and it always includes the panel's
        # threshold so the reference line cannot fall outside the axes and vanish over a quiet
        # window
        self.scale(ax, column, values)
        label = self.YLABELS.get(column)
        if label:
            ax.set_ylabel(label, color=palette['muted'])

    def dress(self, ax, title: str, colour: str, *, bottom: bool = False) -> None:
        """Paint one axis frame: face, horizontal-only grid, hidden spines, title and x ticks."""
        palette = self.palette
        ax.set_facecolor(palette['ax'])
        ax.grid(True, axis='y', color=palette['grid'], lw=self.GRID_WIDTH, zorder=0)
        ax.grid(False, axis='x')
        for side in ('top', 'right', 'left'):
            ax.spines[side].set_visible(False)
        ax.spines['bottom'].set_color(palette['grid'])
        ax.tick_params(colors=palette['muted'], labelsize=self.TICK_SIZE, length=0)
        ax.set_title(title, loc='left', fontsize=self.TITLE_SIZE, fontweight='bold', color=colour,
                     pad=8)
        if not bottom:
            ax.set_xticks([])

    def line(self, ax, moments, values, colour: str, *, fill: bool = True,
             dashed: bool = False) -> None:
        """One series on *ax*, with the area fill under it unless *fill* is off."""
        ax.plot(moments, values, color=colour, lw=self.LINE_WIDTH if not dashed else 2.0,
                zorder=3, solid_joinstyle='round',
                linestyle=(0, (5, 2.4)) if dashed else '-')
        if fill:
            ax.fill_between(moments, values, 0, color=colour, alpha=self.FILL_ALPHA[self.theme],
                            linewidth=0, zorder=2)

    def twin(self, ax, colour: str):
        """A second y axis dressed to the palette: no grid, no spines, ticks in *colour*."""
        right = ax.twinx()
        right.grid(False)
        for side in ('top', 'right', 'left', 'bottom'):
            right.spines[side].set_visible(False)
        right.tick_params(labelsize=self.TICK_SIZE, length=0, colors=colour)
        return right

    def note(self, ax, text: str, *, row: float = 0.92) -> None:
        """One corner annotation in the muted ink."""
        ax.annotate(text, (0.995, row), xycoords='axes fraction', ha='right',
                    fontsize=self.NOTE_SIZE, color=self.palette['muted'], zorder=5)

    def scale(self, ax, column: str, values) -> None:
        """A 0-floored y range that holds the peak (and the threshold), ticking counts as integers."""
        present = values[np.isfinite(values)]
        peak = float(present.max()) if present.size else 0.0
        threshold = self.threshold(column)
        if threshold is not None:
            top = max(peak, threshold[0]) * 1.05
        elif peak > 0:
            top = peak * 1.1
        else:
            # a flat-zero panel gets a fixed integer span instead of an autoscaled 0.00..0.04 axis
            top = 1.0
        ax.set_ylim(0, top if top > 0 else 1.0)
        if column in self.COUNT_PANELS:
            ax.yaxis.set_major_locator(MaxNLocator(integer=True))

    def reference(self, ax, column: str, moments, values) -> None:
        """A dashed threshold the value can be judged against, or the panel's own peak."""
        palette = self.palette
        threshold = self.threshold(column)
        if threshold is not None:
            value, note = threshold
            ax.hlines(value, moments[0], moments[-1], colors=palette['muted'], linestyles='--',
                      linewidths=self.REFERENCE_WIDTH, zorder=1)
            ax.annotate(note, (0.995, 0.92), xycoords='axes fraction', ha='right',
                        fontsize=self.NOTE_SIZE, color=palette['muted'], zorder=4)
            return
        present = np.flatnonzero(np.isfinite(values))
        if not present.size:
            return
        top = int(present[np.argmax(values[present])])
        ax.annotate(f'peak {self.number(values[top])}', (moments[top], values[top]),
                    textcoords='offset points', xytext=(8, 4), fontsize=self.NOTE_SIZE,
                    color=palette['muted'], zorder=4)

    @abstractmethod
    def threshold(self, column: str) -> tuple[float, str] | None:
        """The value *column* is read against and its note, or ``None`` where it has none."""

    def bands(self, ax, values, moments) -> None:
        """A shaded band over each run of missing samples, labelled once over the first one."""
        palette = self.palette
        for position, (first, last) in enumerate(self.gaps(values)):
            # the band reaches the samples on both sides of the hole, so its width is the time the
            # producer was silent, not the span between the first and the last missing sample
            start = moments[first - 1] if first > 0 else moments[first]
            end = moments[last + 1] if last + 1 < len(moments) else moments[last]
            ax.axvspan(start, end, color=palette['muted'], alpha=self.BAND_ALPHA, linewidth=0,
                       zorder=1)
            if position == 0:
                centre = start + (end - start) / 2
                ax.text(centre, 0.95, 'no data', transform=ax.get_xaxis_transform(), ha='center',
                        va='top', fontsize=self.TICK_SIZE, color=palette['muted'], zorder=4)

    @staticmethod
    def gaps(values) -> list[tuple[int, int]]:
        """``(first, last)`` positions of every run of missing samples."""
        runs: list[tuple[int, int]] = []
        start: int | None = None
        for position, absent in enumerate(np.isnan(values)):
            if absent and start is None:
                start = position
            elif not absent and start is not None:
                runs.append((start, position - 1))
                start = None
        if start is not None:
            runs.append((start, len(values) - 1))
        return runs

    @staticmethod
    def number(value: float) -> str:
        """A sample as a note: whole numbers without a decimal tail, fractions with one."""
        return f'{value:.0f}' if float(value).is_integer() else f'{value:.1f}'

    def empty(self, ax) -> None:
        """A panel with nothing to draw says so."""
        palette = self.palette
        ax.set_facecolor(palette['ax'])
        ax.bar([], [])
        ax.set_xticks([])
        ax.set_yticks([])
        for side in ('top', 'right', 'left', 'bottom'):
            ax.spines[side].set_visible(False)
        ax.text(0, 0, 'No data available.', ha='center', va='center', size=20,
                color=palette['text'])

    @classmethod
    def series(cls, rows: list[dict], frequency: str | None = None,
               columns: dict[str, str] | None = None) -> pd.DataFrame | None:
        """The read's rows on the sampling grid *frequency*, renamed with *columns*.

        Both default to the class's own grid and column map.
        """
        if not rows:
            return None
        frequency = frequency if frequency is not None else cls.SAMPLE_FREQUENCY
        columns = columns if columns is not None else cls.COLUMNS
        frame: pd.DataFrame = pd.DataFrame(rows).rename(columns=columns)
        frame['time'] = pd.to_datetime(frame['time'])
        indexed = frame.set_index('time').sort_index()
        # a duplicate sample would make the reindex ambiguous; the newest write is the sample
        samples = cast(pd.DataFrame, indexed.loc[~indexed.index.duplicated(keep='last')])
        grid = pd.date_range(samples.index.min(), samples.index.max(), freq=frequency)
        return samples.reindex(grid)
