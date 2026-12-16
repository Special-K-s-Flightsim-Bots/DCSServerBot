"""``/node statistics``: five coloured panels, thresholds, bands, a broken line over a gap.

WHAT THIS SUITE PINS
--------------------
* the figure carries five axes, one per measured series; the pool panel plots one line per pool in
  the window, every other axis plots exactly one line — a twin axis would add a sixth axes (and a
  second line), so the axes count is the whole assertion;
* each panel draws its series in its own colour, the five colours of the report's palette, so two
  panels never look alike;
* the grid is horizontal only: no vertical gridline is drawn, every horizontal one is visible and
  sits below the data;
* every panel's y-range starts at 0, the flat-zero panel included — a ±0.04 axis is not a range,
  and a flat-zero count panel reads 0..1 with integer ticks rather than 0.00..0.04;
* a threshold the window's values never reach still lies inside the axes, so its reference line is
  visible over a quiet period;
* the pool panel draws four pools in the Okabe-Ito colourblind-safe colours, paired one-to-one with
  four distinct linestyles (solid, dashed, dash-dot, dotted), so two pools are separable with no
  colour perception at all — the four colours are pinned as literals, so a "nicer palette" edit
  fails this suite;
* four pools are a 2x2 legend block (``ncol == 2``, never an orphan row) that lies inside the axes
  and above the highest plotted value, whatever the panel's real size; two pools keep ``ncol == 2``;
* each pool's ceiling is a ``max N seen`` reference that is dotted, muted and translucent
  (alpha < 0.6), so it can never be mistaken for a pool line; the wait panel carries the 500 ms line
  and the unthresholded panels annotate their own peak;
* a minute the node did not write is a NaN inside the plotted y-data, so the line breaks over the
  gap instead of being drawn straight across it — and the NaN sits between the neighbouring
  samples, never at either end;
* the 36-minute hole is banded: one shaded patch over it per panel, spanning from the write before
  the hole to the write after it, and no panel carries any text about the gap;
* the panel titles say what is drawn: no panel claims a ``pool_size`` series (the table has no such
  column) and the asyncio panel names live tasks rather than a queue;
* with no rows at all, every one of the five axes carries the "No data available." text;
* the shipped figure renders to a real PNG whose background is the theme's colour edge to edge
  (no white padding), and the ``theme`` param switches that background;
* the Shipped figure's pixel size, byte count and render time are reported by
  ``test_the_figure_renders_and_its_size_is_reported``.

The ``nodestats`` read is faked; the report definition, the element and matplotlib are the real ones.
"""
from __future__ import annotations

import io
import json
import logging
import struct
import time
import types
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest

import discord

import matplotlib.dates as mdates
from matplotlib.collections import LineCollection
from matplotlib.colors import to_rgba
from matplotlib.patches import Rectangle
from PIL import Image, ImageColor

from core.report import elements
from core.report.env import ReportEnv

#: The report this suite renders, relative to the repository root.
REPORT = Path('plugins/admin/reports/nodestats.json')

#: The configured pool size the first panel is pinned to.
POOL_MAX_SIZE = 35

LOGGER_NAME = 'report-test'

#: The report's palettes, verbatim: the figure, the axes, the grid, the text and the muted ink.
DARK = {'fig': '#0e1114', 'ax': '#12161a', 'grid': '#242b31', 'text': '#c9d3dc', 'muted': '#7d8892'}
LIGHT = {'fig': '#ffffff', 'ax': '#ffffff', 'grid': '#dfe4e9', 'text': '#2b3138', 'muted': '#6b757e'}

#: One line colour per panel, in the order the report stacks them. The pool panel's colour is the
#: first of the pool palette: with one pool in the window it is that pool's own colour.
LINE_COLOURS = ('#0072B2', '#e5b567', '#e08a5b', '#5aa2e0', '#b07be0')

#: The Okabe-Ito colourblind-safe colour of each known pool, as literals: a palette edit fails here.
POOL_COLOURS = {
    'AsyncPool': '#0072B2',
    'SyncPool': '#E69F00',
    'ClusterPool': '#009E73',
    'WebServicePool': '#D55E00',
}

#: The pattern each of those pools is drawn in, in the same order: pattern alone separates two pools.
POOL_STYLES = {
    'AsyncPool': '-',
    'SyncPool': '--',
    'ClusterPool': '-.',
    'WebServicePool': ':',
}

#: The alpha of a pool's ``max N seen`` reference: translucent, so it never reads as a pool line.
REFERENCE_ALPHA = 0.45


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def report_definition() -> dict:
    return json.loads((repo_root() / REPORT).read_text(encoding='utf-8'))


def bot(apool) -> Any:
    """The member of ``DCSServerBot`` a report element touches."""
    return types.SimpleNamespace(log=logging.getLogger(LOGGER_NAME), pool=None, apool=apool,
                                 node=types.SimpleNamespace(name='Node-1'), version='1',
                                 sub_version='0')


class Pool:
    """An ``apool`` double carrying the one attribute the pool panel reads."""

    max_size = POOL_MAX_SIZE


def env(theme: str | None = 'dark') -> ReportEnv:
    report_env = ReportEnv(bot(Pool()))
    report_env.report = 'nodestats.json'
    report_env.embed = discord.Embed(title='Node Statistics (hour)')
    report_env.params = {'node': 'Node-1', 'period': 'hour'}
    if theme is not None:
        report_env.params['theme'] = theme
    return report_env


@pytest.fixture()
def node_stats(monkeypatch):
    """The report's declared element with its read replaced, keeping what it drew.

    ``Graph`` closes the figure once the render returns, so the element keeps the axes and the
    figure's axes list for the assertions — a twin axis would still be in that list.
    """
    import plugins.admin.reports as report_module

    answers: dict[str, list[dict]] = {'rows': []}

    async def fake(pool, *, node, period):
        return answers['rows']

    async def fake_by_pool(pool, *, node, period):
        # the per-pool read: an explicit answer wins, otherwise every node-wide row is one pool's
        if 'pools' in answers:
            return answers['pools']
        return [dict(row, pool='AsyncPool') for row in answers['rows']]

    class Recorded(report_module.NodeStats):
        """The real element, plus a snapshot taken while its figure still exists."""

        axes_drawn: list = []
        figure_axes: list = []

        async def render(self, node: str, period: str, **kwargs):
            await super().render(node=node, period=period)
            figure = self.env.figure
            assert figure is not None, "the figure was closed before it could be inspected"
            type(self).axes_drawn = list(self.axes)
            type(self).figure_axes = list(figure.axes)

    monkeypatch.setattr(report_module, 'NodeStats', Recorded)
    monkeypatch.setattr(report_module.stats_read, 'node_stats', fake)
    monkeypatch.setattr(report_module.stats_read, 'node_stats_by_pool', fake_by_pool, raising=False)
    return Recorded, answers


def graph_for(report_env: ReportEnv) -> elements.Graph:
    """The report's declared ``Graph``, exactly as the JSON states it."""
    definition = report_definition()['elements'][0]
    assert definition['type'] == 'Graph', definition
    return elements.Graph(report_env, **definition['params'])


def row_written_at(moment: datetime, **overrides) -> dict:
    row = {'time': moment, 'pool_available': 34, 'requests_queued': 0, 'requests_wait_ms': 0,
           'dcs_queue': 1, 'asyncio_queue': 2296}
    row.update(overrides)
    return row


def minutes(start: datetime, count: int) -> list[datetime]:
    return [start + timedelta(minutes=index) for index in range(count)]


#: The production hole: the last write at 08:23, the next at 09:00 — 36 minutes with no sample.
HOLE_FIRST, HOLE_LAST = datetime(2026, 12, 9, 8, 23), datetime(2026, 12, 9, 9, 0)


def gapped_rows() -> list[dict]:
    """24 samples up to the hole, then 11 after it: 36 minutes missing in between."""
    before = [row_written_at(moment, pool_available=34 + index % 2)
              for index, moment in enumerate(minutes(datetime(2026, 12, 9, 8, 0), 24))]
    after = [row_written_at(moment, pool_available=35)
             for moment in minutes(HOLE_LAST, 11)]
    return before + after


def quiet_rows() -> list[dict]:
    """A quiet hour whose waits never come near the 500 ms threshold: max 400 ms."""
    return [row_written_at(moment, requests_wait_ms=40 * (index % 11))
            for index, moment in enumerate(minutes(datetime(2026, 12, 9, 8, 0), 60))]


def two_pool_rows() -> tuple[list[dict], list[dict]]:
    """The node-wide read and the per-pool rows: a dry SyncPool at 0 beside an AsyncPool at 8."""
    moments = minutes(datetime(2026, 12, 9, 8, 0), 10)
    node_wide = [row_written_at(moment, pool_available=0) for moment in moments]
    per_pool = ([dict(row_written_at(moment, pool_available=0), pool='SyncPool')
                 for moment in moments]
                + [dict(row_written_at(moment, pool_available=8), pool='AsyncPool')
                   for moment in moments])
    return node_wide, per_pool


def pool_rows(spec: dict[str, int], count: int = 10) -> tuple[list[dict], list[dict]]:
    """The node-wide read and one series per pool, each at its own availability in the window."""
    moments = minutes(datetime(2026, 12, 9, 8, 0), count)
    node_wide = [row_written_at(moment, pool_available=min(spec.values())) for moment in moments]
    per_pool = [dict(row_written_at(moment, pool_available=value), pool=name)
                for name, value in spec.items() for moment in moments]
    return node_wide, per_pool


def four_pool_rows() -> tuple[list[dict], list[dict]]:
    """Every known pool in one window, at four different availabilities so the lines differ."""
    return pool_rows({'AsyncPool': 30, 'SyncPool': 12, 'ClusterPool': 5, 'WebServicePool': 1})


def legend_entries(ax) -> dict[str, Any]:
    """Label -> the pool line it names, in the order the block reads (the drawing order)."""
    legend = ax.get_legend()
    assert legend is not None, "the pool panel carries no legend"
    labels = [text.get_text() for text in legend.get_texts()]
    assert len(labels) == len(ax.lines), f"{len(labels)} entries for {len(ax.lines)} lines"
    return dict(zip(labels, ax.lines))


def legend_box(ax) -> Any:
    """The legend's window extent in the axes' own fraction, measured on the drawn canvas."""
    ax.get_figure().canvas.draw()
    legend = ax.get_legend()
    assert legend is not None, "the pool panel carries no legend"
    return legend.get_window_extent().transformed(ax.transAxes.inverted())


def peak_of(ax) -> float:
    """The highest value any pool line on *ax* reaches."""
    return max(float(np.nanmax(np.asarray(line.get_ydata(), dtype=float))) for line in ax.lines)


def texts_of(ax) -> list[str]:
    return [text.get_text() for text in ax.texts]


def gap_words_of(ax) -> list[str]:
    """Every text on *ax* that says in words what the band already shows."""
    return [text for text in texts_of(ax) if 'no data' in text.lower()]


def corner_pixel(data: bytes) -> tuple[int, int, int]:
    """The colour of the saved PNG's top-left pixel."""
    image = Image.open(io.BytesIO(data)).convert('RGB')
    return cast(tuple[int, int, int], image.getpixel((0, 0)))


# ═══════════════════════════════════════════════════ 1. five panels, one series each


@pytest.mark.asyncio
async def test_the_figure_has_five_panels_with_one_line_each(node_stats):
    """The pool panel draws one line per pool present in the window; the other four draw one line.

    A twin axis is a SECOND axes on the same figure, so five axes is still five panels; the pool
    panel is the only one allowed more than one line, and it carries one per pool.
    """
    NodeStats, answers = node_stats
    answers['rows'], answers['pools'] = two_pool_rows()
    await graph_for(env()).render()

    figure_axes = NodeStats.figure_axes
    assert len(figure_axes) == 5, f"the figure carries {len(figure_axes)} axes"
    # two pools in the window: SyncPool and AsyncPool, one line each
    assert len(figure_axes[0].lines) == 2, \
        f"the pool panel plots {len(figure_axes[0].lines)} lines for two pools"
    for index in range(1, 5):
        assert len(figure_axes[index].lines) == 1, \
            f"panel {index} plots {len(figure_axes[index].lines)} lines on one axis"


def test_the_report_definition_declares_one_row_per_panel():
    """The JSON is what decides how many axes exist; a missing row would drop a series silently."""
    params = report_definition()['elements'][0]['params']
    assert params['cols'] == 1
    assert params['rows'] == 5
    rows = [entry['row'] for entry in params['elements'][0]['params']]
    assert rows == [0, 1, 2, 3, 4], rows


def test_the_element_never_builds_a_twin_axis():
    """A ``twinx`` mixes two units on one picture; the module must not carry the call at all."""
    source = (repo_root() / 'plugins/admin/reports.py').read_text(encoding='utf-8')
    assert 'twinx' not in source
    assert 'twiny' not in source


# ═══════════════════════════════════════════════════ 2. the gap breaks the line


@pytest.mark.asyncio
async def test_a_missing_minute_is_a_nan_inside_the_plotted_line(node_stats):
    """The 36-minute hole must break every panel's line, not be interpolated across."""
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    await graph_for(env()).render()

    for index, ax in enumerate(NodeStats.figure_axes):
        ydata = np.asarray(ax.lines[0].get_ydata(), dtype=float)
        missing = np.flatnonzero(np.isnan(ydata))
        assert missing.size, f"panel {index} was drawn straight across the hole"
        # a NaN at either end would mean a truncated series, not a gap
        assert missing[0] > 0 and missing[-1] < ydata.size - 1, f"panel {index}'s NaN is at an end"

    first = NodeStats.figure_axes[0].lines[0]
    ydata = np.asarray(first.get_ydata(), dtype=float)
    missing = np.flatnonzero(np.isnan(ydata))
    # the plotted positions must be the grid's own missing minutes, not an off-by-one artefact
    frame = NodeStats.series(answers['rows'])
    assert frame is not None
    frame_missing = np.flatnonzero(frame['Available'].isna().to_numpy())
    assert np.array_equal(missing, frame_missing), (missing, frame_missing)
    # every NaN is a minute strictly between the two writes that bracket the hole
    for position in missing:
        inside = frame.index[position]
        assert HOLE_FIRST < inside < HOLE_LAST, inside
    assert missing.size == 36, f"the hole is {missing.size} minutes, not 36"
    assert ydata.size == 71, f"the grid is {ydata.size} minutes, not 71"


# ═══════════════════════════════════════════════════ 3. the titles are honest


@pytest.mark.asyncio
async def test_every_panel_title_names_what_it_draws(node_stats):
    """The pool panel draws availability (there is no ``pool_size`` column), the last draws tasks."""
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    await graph_for(env()).render()

    axes = NodeStats.figure_axes
    # the titles are left-aligned, so the left title is the one the reader sees
    titles = [ax.get_title(loc='left') for ax in axes]
    assert 'available connections' in titles[0].lower(), titles
    assert 'pool size' not in ' '.join(titles).lower(), titles
    assert 'pool_size' not in ' '.join(titles).lower(), titles
    assert 'tasks' in titles[4].lower(), titles
    assert 'queue' not in titles[4].lower(), titles
    assert 'DCS queue' in titles[3], titles
    for index, title in enumerate(titles):
        assert title, f"panel {index} has no title"
    for index, ax in enumerate(axes):
        assert ax.get_title(loc='center') == '', f"panel {index} draws a second, centred title"


# ═══════════════════════════════════════════════════ 4. the empty state covers every panel


@pytest.mark.asyncio
async def test_no_rows_puts_the_sentence_on_every_panel(node_stats):
    """The report can span five panels, so an empty read must say so on all five."""
    NodeStats, answers = node_stats
    answers['rows'] = []
    await graph_for(env()).render()

    figure_axes = NodeStats.figure_axes
    assert len(figure_axes) == 5
    for index, ax in enumerate(figure_axes):
        assert 'No data available.' in texts_of(ax), f"panel {index} carries {texts_of(ax)}"


# ═══════════════════════════════════════════════════ 5. one colour, one theme


@pytest.mark.asyncio
async def test_each_panel_draws_its_series_in_its_own_colour(node_stats):
    """Five series, five colours: a reader can tell the panels apart without reading the titles."""
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    await graph_for(env()).render()

    colours = [ax.lines[0].get_color() for ax in NodeStats.figure_axes]
    assert colours == list(LINE_COLOURS), colours
    assert len(set(colours)) == len(colours) == 5, colours
    for index, ax in enumerate(NodeStats.figure_axes):
        assert ax.lines[0].get_linewidth() == pytest.approx(2.3), f"panel {index} line width"


@pytest.mark.asyncio
async def test_each_panel_fills_the_area_under_its_line(node_stats):
    """The fill is the panel's own colour, half-transparent, and it stops at zero."""
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    await graph_for(env()).render()

    for index, ax in enumerate(NodeStats.figure_axes):
        # the threshold's LineCollection carries no alpha, so only the fill is left here
        fills = [collection for collection in ax.collections
                 if collection.get_alpha() is not None]
        assert len(fills) == 1, f"panel {index} carries {len(ax.collections)} collections"
        assert fills[0].get_alpha() == pytest.approx(0.22), f"panel {index} fill alpha"
        assert tuple(fills[0].get_facecolor()[0]) == pytest.approx(
            to_rgba(LINE_COLOURS[index], 0.22)), f"panel {index} fill colour"


def test_a_typo_in_the_theme_param_falls_back_to_dark():
    """A report must never raise over a theme name; an unknown one is the default palette."""
    import plugins.admin.reports as report_module

    assert report_module.NodeStats.theme_for('light') == 'light'
    assert report_module.NodeStats.theme_for('dark') == 'dark'
    assert report_module.NodeStats.theme_for('cerise') == 'dark'
    assert report_module.NodeStats.theme_for(None) == 'dark'


# ═══════════════════════════════════════════════════ 6. the grid, the floor, the notes


@pytest.mark.asyncio
async def test_the_grid_is_horizontal_only_and_sits_below_the_data(node_stats):
    """A vertical gridline is a second reading of the x axis: the panels carry horizontal ones only."""
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    await graph_for(env()).render()

    for index, ax in enumerate(NodeStats.figure_axes):
        drawn = [line for line in ax.get_xgridlines() if line.get_visible()]
        assert not drawn, f"panel {index} draws {len(drawn)} vertical gridlines"
        horizontal = [line for line in ax.get_ygridlines() if line.get_visible()]
        assert horizontal, f"panel {index} draws no horizontal gridline"
        for line in horizontal:
            assert line.get_color() == DARK['grid'], f"panel {index} grid colour"
            assert line.get_linewidth() == pytest.approx(0.9), f"panel {index} grid width"
            assert line.get_zorder() < ax.lines[0].get_zorder(), f"panel {index} grid over the data"


@pytest.mark.asyncio
async def test_every_panel_starts_its_y_range_at_zero(node_stats):
    """Counts and milliseconds are non-negative: a y-range below zero is noise, not a value."""
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    await graph_for(env()).render()

    for index, ax in enumerate(NodeStats.figure_axes):
        bottom, top = ax.get_ylim()
        assert bottom == pytest.approx(0), f"panel {index} starts at {bottom}"
        assert top > 0, f"panel {index} has an empty y-range: {bottom}..{top}"

    # queued requests is zero for the whole window: it still gets 0..>0, not -0.04..0.04
    flat = NodeStats.figure_axes[1]
    values = np.asarray(flat.lines[0].get_ydata(), dtype=float)
    assert np.nanmax(values) == 0 and np.nanmin(values) == 0, values
    assert flat.get_ylim()[0] == pytest.approx(0)


@pytest.mark.asyncio
async def test_a_flat_zero_count_panel_has_a_one_high_integer_axis(node_stats):
    """A panel every sample of which is 0 must read 0..1 with integer ticks, not 0.00..0.04."""
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    await graph_for(env()).render()

    flat = NodeStats.figure_axes[1]  # queued requests: zero across the whole window
    values = np.asarray(flat.lines[0].get_ydata(), dtype=float)
    assert np.nanmax(values) == 0, values
    bottom, top = flat.get_ylim()
    assert bottom == pytest.approx(0)
    assert top == pytest.approx(1.0), f"flat-zero panel spans {bottom}..{top}"
    ticks = np.asarray(flat.get_yticks(), dtype=float)
    assert ticks.size and np.allclose(ticks, np.round(ticks)), ticks
    # integer ticks for the count panels run along the whole range, the non-zero ones included
    for index in (1, 3, 4):
        count_ticks = np.asarray(NodeStats.figure_axes[index].get_yticks(), dtype=float)
        assert np.allclose(count_ticks, np.round(count_ticks)), (index, count_ticks)


@pytest.mark.asyncio
async def test_a_threshold_outside_the_data_range_is_inside_the_axes(node_stats):
    """A quiet window must not push the 500 ms reference line off the top where it cannot be seen."""
    NodeStats, answers = node_stats
    answers['rows'] = quiet_rows()
    await graph_for(env()).render()

    wait = NodeStats.figure_axes[2]
    values = np.asarray(wait.lines[0].get_ydata(), dtype=float)
    assert np.nanmax(values) < 500, values
    bottom, top = wait.get_ylim()
    assert bottom == pytest.approx(0)
    assert top > 500, f"the 500 ms threshold sits outside 0..{top}"


@pytest.mark.asyncio
async def test_the_threshold_panels_are_noted_and_the_others_show_their_peak(node_stats):
    """The pool panel notes each pool's measured ceiling; wait notes 500 ms; the rest their peak."""
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    await graph_for(env()).render()

    texts = [texts_of(ax) for ax in NodeStats.figure_axes]
    # the measured ceiling of the one pool in the window, never the configured maximum
    assert 'max 35 seen' in texts[0], texts[0]
    assert f'max {POOL_MAX_SIZE}' not in texts[0], texts[0]
    assert '>500 ms hurts' in texts[2], texts[2]
    for index in (1, 3, 4):
        peaks = [text for text in texts[index] if text.startswith('peak ')]
        assert len(peaks) == 1, f"panel {index} carries {texts[index]}"
    # a threshold panel keeps the threshold note only, a peak panel has no threshold to note
    assert not [text for text in texts[0] + texts[2] if text.startswith('peak ')]


@pytest.mark.asyncio
async def test_the_wait_threshold_is_a_dashed_muted_line(node_stats):
    """The note is worthless without the line it labels: 500 ms must be a line on the panel.

    The pool panel's ceiling is per pool and is pinned separately: it is dotted and translucent so
    it is never read as a pool line.
    """
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    await graph_for(env()).render()

    ax = NodeStats.figure_axes[2]
    references = [collection for collection in ax.collections
                  if isinstance(collection, LineCollection)]
    assert len(references) == 1, f"the wait panel carries {len(references)} reference lines"
    reference = references[0]
    assert reference.get_colors()[0] == pytest.approx(to_rgba(DARK['muted']))
    assert reference.get_linewidth()[0] == pytest.approx(1.0)
    # a dashed line: the on/off pattern is (0, [3.7, 1.6]) at this line width
    offset, pattern = reference.get_linestyle()[0]
    assert offset == 0 and pattern
    vertices = np.asarray(reference.get_paths()[0].vertices, dtype=float)
    assert vertices[:, 1].max() == pytest.approx(500.0)


# ═══════════════════════════════════════════════════ 6b. the pool panel, readable without colour


@pytest.mark.asyncio
async def test_four_pools_are_a_two_column_legend_inside_the_axes(node_stats):
    """Four pools must not wrap to three-then-one: that orphan row reads as a legend below the axes.

    The block is measured on the drawn canvas, so the panel's real size decides it: it has to lie
    inside the axes AND above the highest plotted value.
    """
    NodeStats, answers = node_stats
    answers['rows'], answers['pools'] = four_pool_rows()
    await graph_for(env()).render()

    pool_ax = NodeStats.figure_axes[0]
    assert len(pool_ax.lines) == 4, f"the pool panel draws {len(pool_ax.lines)} lines for four pools"
    legend = pool_ax.get_legend()
    assert legend is not None, "the pool panel carries no legend"
    labels = [text.get_text() for text in legend.get_texts()]
    assert labels == ['AsyncPool', 'ClusterPool', 'SyncPool', 'WebServicePool'], labels
    assert legend._ncols == 2, f"four pools wrap to {legend._ncols} columns"

    box = legend_box(pool_ax)
    assert box.x0 >= 0 and box.x1 <= 1, f"the legend runs outside the axes horizontally: {box}"
    assert box.y0 >= 0 and box.y1 <= 1, f"the legend runs outside the axes: {box}"
    peak = peak_of(pool_ax)
    top = pool_ax.get_ylim()[1]
    assert box.y0 * top > peak, \
        f"the legend sits on the lines: its bottom is {box.y0 * top:.2f}, the peak {peak}"


@pytest.mark.asyncio
async def test_the_four_pool_lines_carry_four_distinct_linestyles(node_stats):
    """Colour alone is not enough: the pattern is what separates two pools for a colourblind reader."""
    NodeStats, answers = node_stats
    answers['rows'], answers['pools'] = four_pool_rows()
    await graph_for(env()).render()

    pool_ax = NodeStats.figure_axes[0]
    entries = legend_entries(pool_ax)
    assert set(entries) == set(POOL_STYLES), entries
    drawn = {name: entries[name].get_linestyle() for name in POOL_STYLES}
    assert drawn == POOL_STYLES, drawn
    assert len(set(drawn.values())) == 4, drawn
    # the legend sample shows that same pattern beside the label, not only the colour
    samples = pool_ax.get_legend().legend_handles
    assert len(samples) == len(POOL_STYLES), samples
    for (name, line), sample in zip(entries.items(), samples):
        assert sample.get_linestyle() == line.get_linestyle(), name
        assert sample.get_color() == line.get_color(), name


@pytest.mark.asyncio
async def test_the_four_pool_colours_are_the_colourblind_safe_set(node_stats):
    """The palette is pinned as literals: SyncPool and WebServicePool were indistinguishable blue."""
    NodeStats, answers = node_stats
    answers['rows'], answers['pools'] = four_pool_rows()
    await graph_for(env()).render()

    pool_ax = NodeStats.figure_axes[0]
    entries = legend_entries(pool_ax)
    drawn = {name: entries[name].get_color() for name in POOL_COLOURS}
    assert drawn == POOL_COLOURS, drawn
    assert len(set(drawn.values())) == 4, drawn


@pytest.mark.asyncio
async def test_two_pools_keep_a_two_column_legend(node_stats):
    """CONTROL: a two-pool window still draws two lines, two entries, and stays at two columns."""
    NodeStats, answers = node_stats
    answers['rows'], answers['pools'] = two_pool_rows()
    await graph_for(env()).render()

    pool_ax = NodeStats.figure_axes[0]
    assert len(pool_ax.lines) == 2, f"the pool panel draws {len(pool_ax.lines)} lines"
    legend = pool_ax.get_legend()
    assert legend is not None
    labels = [text.get_text() for text in legend.get_texts()]
    assert labels == ['AsyncPool', 'SyncPool'], labels
    assert legend._ncols == 2, legend._ncols
    assert legend.get_frame_on() is False, "the legend carries a frame"
    for text in legend.get_texts():
        assert text.get_fontsize() >= NodeStats.TICK_SIZE, text.get_fontsize()
    box = legend_box(pool_ax)
    assert box.y0 >= 0 and box.y1 <= 1, box


@pytest.mark.asyncio
async def test_every_max_seen_reference_is_a_dotted_muted_line(node_stats):
    """The ceiling is a reference, not a fifth pool: dotted, muted, and translucent under 0.6."""
    NodeStats, answers = node_stats
    answers['rows'], answers['pools'] = pool_rows(
        {'AsyncPool': 30, 'SyncPool': 12, 'ClusterPool': 5, 'WebServicePool': 1})
    await graph_for(env()).render()

    pool_ax = NodeStats.figure_axes[0]
    references = [collection for collection in pool_ax.collections
                  if isinstance(collection, LineCollection)]
    assert len(references) == 4, f"the pool panel carries {len(references)} reference lines"

    for reference in references:
        ink = reference.get_colors()[0]
        assert ink[:3] == pytest.approx(to_rgba(DARK['muted'])[:3]), ink
        assert ink[3] < 0.6, f"the reference is drawn at alpha {ink[3]}"
        assert ink[3] == pytest.approx(REFERENCE_ALPHA), ink
        offset, pattern = reference.get_linestyle()[0]
        assert offset == 0 and pattern, reference.get_linestyle()
        # dotted: the first on-stroke is a single pixel, not the pools' 3.7 or 6.4 dash
        assert pattern[0] == pytest.approx(1.0), pattern
        assert reference.get_linewidth()[0] == pytest.approx(1.0)

    # the note beside it carries the same muted, translucent ink
    notes = [text for text in pool_ax.texts if text.get_text().startswith('max ')]
    assert len(notes) == 4, texts_of(pool_ax)
    for note in notes:
        assert to_rgba(note.get_color())[3] < 0.6, note.get_color()


# ═══════════════════════════════════════════════════ 7. a hole is a band, not just a break


@pytest.mark.asyncio
async def test_a_run_of_missing_minutes_is_a_band_and_no_gap_words(node_stats):
    """On a flat panel a break is invisible: the band is what shows the node went silent.

    The shading is the whole statement, so no axis may carry a word about the gap — this pin turns
    red the moment one is printed again, on any panel.
    """
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    await graph_for(env()).render()

    expected_width = mdates.date2num(HOLE_LAST) - mdates.date2num(HOLE_FIRST)
    for index, ax in enumerate(NodeStats.figure_axes):
        bands = [patch for patch in ax.patches if isinstance(patch, Rectangle)]
        assert len(bands) == 1, f"panel {index} bands {len(bands)} runs"
        band = bands[0]
        assert band.get_x() == pytest.approx(mdates.date2num(HOLE_FIRST)), index
        # the band reaches the writes on both sides, so its width IS the 36 minutes of silence
        assert band.get_width() == pytest.approx(expected_width), index
        assert band.get_alpha() == pytest.approx(0.10), index
        assert band.get_facecolor() == pytest.approx(to_rgba(DARK['muted'], 0.10)), index
        assert not gap_words_of(ax), f"panel {index} labels the gap: {texts_of(ax)}"


def test_the_gap_finder_returns_whole_runs():
    """One run per hole, and a series without a hole has none — the band is never invented."""
    import plugins.admin.reports as report_module

    values = np.array([1.0, np.nan, np.nan, 2.0, 3.0, np.nan, 4.0])
    assert report_module.NodeStats.gaps(values) == [(1, 2), (5, 5)]
    assert report_module.NodeStats.gaps(np.array([1.0, 2.0, 3.0])) == []
    assert report_module.NodeStats.gaps(np.array([np.nan, 1.0, np.nan])) == [(0, 0), (2, 2)]


# ═══════════════════════════════════════════════════ 8. the shipped figure


@pytest.mark.asyncio
async def test_the_figure_renders_and_its_size_is_reported(node_stats):
    """The PDF-free size check: read the PNG's own IHDR instead of computing inches x dpi."""
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    report_env = env()
    started = time.perf_counter()
    await graph_for(report_env).render()
    elapsed_ms = (time.perf_counter() - started) * 1000

    assert report_env.buffer is not None, "the figure was not saved"
    data = report_env.buffer.getvalue()
    assert data[:8] == b'\x89PNG\r\n\x1a\n', "the buffer is not a PNG"
    width, height = struct.unpack('>II', data[16:24])
    assert width > 0 and height > 0
    print(f"nodestats.png {width}x{height} px, {len(data)} bytes, {elapsed_ms:.0f} ms to render")
    report_env.buffer.close()


@pytest.mark.asyncio
async def test_the_saved_png_is_the_theme_colour_edge_to_edge(node_stats):
    """``bbox_inches='tight'`` pads the canvas: a white pad on a dark figure is a visible frame."""
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()

    dark_env = env()
    await graph_for(dark_env).render()
    dark_png = dark_env.buffer.getvalue()
    dark_env.buffer.close()
    assert corner_pixel(dark_png) == ImageColor.getrgb(DARK['fig']), corner_pixel(dark_png)

    light_env = env(theme='light')
    await graph_for(light_env).render()
    light_png = light_env.buffer.getvalue()
    light_env.buffer.close()
    assert corner_pixel(light_png) == ImageColor.getrgb(LIGHT['fig']), corner_pixel(light_png)
    # the theme moves the panels too, not just the frame
    assert corner_pixel(dark_png) != corner_pixel(light_png)
