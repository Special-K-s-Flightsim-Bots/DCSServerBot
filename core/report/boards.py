"""One ranked board per axis, on the shared panel palette.

Every board ranks its own population, so the names on one board need not appear on another. The
caller hands a board its rows already ranked and limited; this module draws them and never sorts
them, and it knows no table, no column and no plugin.

``BoardPainter`` paints one board on the axis it is handed: palette, frame, title, unit, row,
measured name column, tint, bar and empty state. An element that owns exactly one axis inherits it
and passes its own axis, so a plugin can replace a single panel of a report by declaring its own
``BoardPainter`` element. ``Leaderboards`` is the grid wrapper: it declares the boards of one
figure and paints one per axis from a mapping of rows keyed by the board's name.
"""
from __future__ import annotations

from matplotlib import pyplot as plt
from matplotlib.font_manager import FontProperties
from matplotlib.patches import Rectangle
from matplotlib.textpath import TextPath

from .paint import PaintedPanels

__all__ = ['BoardPainter', 'Leaderboards']


class BoardPainter:
    """The paint of one ranked board on one axis: frame, title, unit, rows, tints, bars, empty state.

    A subclass declares ``COLOURS`` (one accent per board key), ``UNITS`` (the unit printed top-right
    of a board) and ``FORMATS`` (the format spec of a value), all keyed by the board's own name. A
    board's rows are ``[{'name': str, 'value': float}, ...]``, already in rank order: the first row
    is that board's peak, which the bars are scaled against.

    The first three rows sit on a tint of the board's accent, and their name and value are drawn in
    white so they read on it. The name column is measured on the board's own axis, so a long name on
    one board never narrows another board's column.
    """

    #: The theme palettes, and the one a board gets when its ``theme`` names no palette.
    PALETTES: dict[str, dict[str, str]] = PaintedPanels.PALETTES
    DEFAULT_THEME = PaintedPanels.DEFAULT_THEME

    #: One accent per board, keyed by board name.
    COLOURS: dict[str, str] = {}

    #: The unit printed top-right of a board, keyed by board name.
    UNITS: dict[str, str] = {}

    #: The format spec a value is printed with, keyed by board name.
    FORMATS: dict[str, str] = {}

    #: The most rows one board draws, however many its caller supplied.
    MAX_ROWS = 10

    #: Characters of a name a board shows, the ellipsis included; a longer name is cut, never
    #: wrapped.
    NAME_CHARS = 24

    #: The shortest a name is cut to when the measured column would not otherwise fit.
    MIN_NAME_CHARS = 6

    #: The widest a name column may be, as a fraction of the panel's width.
    NAME_SPAN = 0.44

    #: Alpha of the band behind the first, second and third row.
    TINTS: tuple[float, ...] = (0.34, 0.24, 0.16)

    #: Title, unit, rank, name and value inks, in points, and the empty state's sentence.
    TITLE_SIZE = 13
    UNIT_SIZE = 9
    RANK_SIZE = 8.5
    NAME_SIZE = 9.5
    VALUE_SIZE = 9.5
    EMPTY_SIZE = 20

    #: The caption line's height above the panel, and the least air between the title and the unit.
    CAPTION_Y = 1.02
    CAPTION_GAP = 0.04

    #: The fraction of the axis, from the top down, that a board's rows fill.
    ROWS_SPAN = 0.92

    #: A row: the rank ends here, the name column starts here, the value column ends here and the
    #: bar starts here, reaching ``BAR_END``.
    RANK_X = 0.05
    NAME_X = 0.06
    VALUE_X = 0.43
    BAR_X = 0.50
    BAR_END = 0.99

    #: The least a bar spans, as a fraction of the panel's width.
    BAR_FLOOR = 0.30

    #: The gaps between the name column and the value column, and between the value and the bar.
    VALUE_GAP = 0.03
    BAR_GAP = 0.07

    #: The bar's height and its vertical offset inside its row, both fractions of the row.
    BAR_HEIGHT = 0.4
    BAR_OFFSET = 0.28

    #: Alpha of the scale bar behind every row.
    BAR_ALPHA = 0.55

    @property
    def palette(self) -> dict[str, str]:
        """The ink of the board's theme."""
        return self.PALETTES[self.theme]

    @classmethod
    def theme_for(cls, theme: str | None) -> str:
        """The palette name for *theme*; an unknown one is the default, never an error."""
        return theme if theme in cls.PALETTES else cls.DEFAULT_THEME

    def threshold(self, column: str) -> tuple[float, str] | None:
        """A board judges no value against a threshold; it carries none."""
        return None

    def paint_figure(self) -> None:
        """Paint the figure face in the theme's background, edge to edge."""
        figure = self.env.figure
        if figure is None:
            return
        figure.set_facecolor(self.palette['fig'])
        figure.patch.set_facecolor(self.palette['fig'])

    def board(self, ax, key: str, title: str, rows: list[dict]) -> None:
        """Dress one axis as a board and draw its rows, or the empty state when it has none.

        A board longer than ``MAX_ROWS`` is drawn down to it. Its name column is measured on *ax*,
        from its own rows, before anything is drawn on it.
        """
        colour = self.COLOURS[key]
        self.frame(ax)
        self.caption(ax, title, self.UNITS[key], colour)
        drawn = list(rows)[:self.MAX_ROWS]
        if not drawn:
            ax.text(0.5, 0.5, 'No data available.', transform=ax.transAxes, ha='center',
                    va='center', size=self.EMPTY_SIZE, color=self.palette['text'])
            return
        cut, span = self.name_column(drawn, ax)
        layout = self.columns(span)
        peak = float(drawn[0]['value'])
        height = self.ROWS_SPAN / len(drawn)
        spec = self.FORMATS[key]
        for position, row in enumerate(drawn):
            self.row(ax, colour, position, height, peak, row, cut, spec, layout)

    def caption(self, ax, title: str, unit: str, colour: str) -> None:
        """The line above the board: the title at the left, the unit at the right edge when it fits.

        Both are measured on *ax* at their own size. A unit that would reach the title is dropped:
        the title is drawn whole either way, and neither is ever clipped.
        """
        ax.text(0.0, self.CAPTION_Y, title, transform=ax.transAxes, ha='left', va='bottom',
                fontsize=self.TITLE_SIZE, fontweight='bold', color=colour, clip_on=False)
        if not unit or not self.caption_fits(ax, title, unit):
            return
        ax.text(1.0, self.CAPTION_Y, unit, transform=ax.transAxes, ha='right', va='bottom',
                fontsize=self.UNIT_SIZE, color=self.palette['muted'], clip_on=False)

    def caption_fits(self, ax, title: str, unit: str) -> bool:
        """Whether *title* and *unit* both fit on the caption line of *ax*, with air between them."""
        panel = self.panel_points(ax)
        if panel <= 0:
            return False
        ink = self.ink(title, self.TITLE_SIZE, 'bold') + self.ink(unit, self.UNIT_SIZE)
        return ink + self.CAPTION_GAP * panel <= panel

    def name_column(self, rows: list[dict], ax) -> tuple[int, float]:
        """The name column of one board: the character cut and its width as a fraction of a panel.

        The widest name drawn is measured at the drawn font size on *ax*, and the cut tightened
        until that column fits — so no name wraps and the bar keeps its floor.
        """
        names = [str(row['name']) for row in rows]
        cut = self.NAME_CHARS
        span = self.measure(ax, names, cut)
        while span > self.widest_name_column() and cut > self.MIN_NAME_CHARS:
            cut -= 1
            span = self.measure(ax, names, cut)
        return cut, span

    def widest_name_column(self) -> float:
        """The widest name column that still leaves the bar its floor."""
        reserve = self.BAR_END - self.BAR_FLOOR - self.NAME_X - self.VALUE_GAP - self.BAR_GAP
        return min(self.NAME_SPAN, reserve)

    @staticmethod
    def panel_points(ax) -> float:
        """The width of *ax* in points, or zero when it has no figure to measure against."""
        if ax is None or ax.figure is None:
            return 0.0
        return ax.get_position().width * ax.figure.get_figwidth() * 72.0

    @staticmethod
    def ink(text: str, size: float, weight: str = 'normal') -> float:
        """The width *text* takes at *size* points in *weight*, in points."""
        path = TextPath((0, 0), text, size=size,
                        prop=FontProperties(size=size, weight=weight))
        return float(path.get_extents().width)

    def measure(self, ax, names: list[str], cut: int) -> float:
        """The widest of *names*, cut to *cut* characters, as a fraction of *ax*'s width."""
        panel = self.panel_points(ax)
        if not names or panel <= 0:
            return 0.0
        return max(self.ink(self.shorten(name, cut), self.NAME_SIZE) for name in names) / panel

    def columns(self, span: float) -> tuple[float, float, float]:
        """``(value right edge, bar start, bar span)`` for a name column of *span*."""
        value = max(self.VALUE_X, self.NAME_X + span + self.VALUE_GAP)
        bar = max(self.BAR_X, value + self.BAR_GAP)
        return value, bar, self.BAR_END - bar

    def frame(self, ax) -> None:
        """The axis of a board: the palette face, no spines, no ticks, a unit square."""
        ax.set_facecolor(self.palette['ax'])
        ax.grid(False)
        for side in ('top', 'right', 'left', 'bottom'):
            ax.spines[side].set_visible(False)
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)

    def row(self, ax, colour: str, position: int, height: float, peak: float, row: dict,
            cut: int, spec: str, layout: tuple[float, float, float]) -> None:
        """One ranked row: its tint, rank, name, value and its bar against the board's peak."""
        palette = self.palette
        value_x, bar_x, bar_span = layout
        top = self.ROWS_SPAN - (position + 1) * height
        tinted = position < len(self.TINTS)
        if tinted:
            ax.add_patch(Rectangle((0, top), 1, height * 0.92, facecolor=colour,
                                   alpha=self.TINTS[position], edgecolor='none', zorder=1))
        ink = '#ffffff' if tinted else palette['text']
        middle = top + height / 2
        ax.text(self.RANK_X, middle, f'{position + 1}', ha='right', va='center',
                fontsize=self.RANK_SIZE, color=palette['muted'], fontweight='bold')
        ax.text(self.NAME_X, middle, self.escape(self.shorten(row['name'], cut)), ha='left',
                va='center', fontsize=self.NAME_SIZE, color=ink)
        ax.text(value_x, middle, spec.format(row['value']), ha='right', va='center',
                fontsize=self.VALUE_SIZE, color=ink)
        # the bar is a fraction of this board's own peak, so a short board still fills its space
        fraction = float(row['value']) / peak if peak > 0 else 0.0
        span = max(0.0, min(fraction, 1.0)) * bar_span
        ax.add_patch(Rectangle((bar_x, top + height * self.BAR_OFFSET), span,
                               height * self.BAR_HEIGHT, facecolor=colour, alpha=self.BAR_ALPHA,
                               edgecolor='none', zorder=2))

    def shorten(self, name, cut: int) -> str:
        """A name cut to *cut* characters, elided with an ellipsis when it does not fit."""
        text = str(name)
        if len(text) <= cut:
            return text
        return text[:cut - 1] + '…'

    @staticmethod
    def escape(text: str) -> str:
        """*text* as matplotlib reads it literally, not as math."""
        return text.replace('\\', r'\\').replace('$', r'\$')


class Leaderboards(BoardPainter, PaintedPanels):
    """One declared board per axis of the figure's grid, painted from one mapping of rows.

    A subclass declares ``PANELS`` (``(board key, title)`` in the order its axes are laid out) and
    the painter's ``COLOURS``/``UNITS``/``FORMATS``. ``paint`` receives the rows of every board,
    keyed by board name; a board the mapping does not mention is drawn empty.

    Each board measures its own name column, so the value column of a board is placed for that
    board's names alone.
    """

    #: ``(board key, panel title)`` per board, in the order the figure's axes are laid out.
    PANELS: tuple[tuple[str, str], ...] = ()

    #: The margins the grid fills, in figure fractions: a board grid runs edge to edge.
    MARGINS: dict[str, float] = {'left': 0.035, 'right': 0.985, 'top': 0.955, 'bottom': 0.055}

    def __init__(self, env, rows: int, cols: int, params: list[dict],
                 theme: str = PaintedPanels.DEFAULT_THEME, wspace: float = 0.5,
                 hspace: float = 0.5):
        super().__init__(env, rows, cols, params, theme=theme, wspace=wspace, hspace=hspace)
        plt.subplots_adjust(**self.MARGINS)

    def paint(self, boards: dict[str, list[dict]]) -> None:
        """Paint every declared board on its own axis: its rows, or its empty state."""
        self.paint_figure()
        for ax, (key, title) in zip(self.axes, self.PANELS):
            self.board(ax, key, title, boards.get(key) or [])
