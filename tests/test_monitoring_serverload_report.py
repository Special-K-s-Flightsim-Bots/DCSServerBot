"""``/serverload``: seven house-style panels, two of them a correlation pair on a twin axis.

WHAT THIS SUITE PINS
--------------------
* the figure carries nine axes: the seven panels plus the two twin axes of the correlation pair;
* every panel title is the one ``PANELS`` declares, in the declaration's order, and the declared
  column is the series the panel draws first — the declaration is what the paint reads, and no
  title is stated twice in the module;
* no drawn panel plots the players count on its own: where players is drawn, a second series
  shares the panel;
* only the players count ticks as integers; the CPU percentage axis is fitted by its own call and
  ticked at a step that resolves that range — whole percents over a few of them, fractions below
  one — so a node view whose summed CPU exceeds 100 is drawn in full;
* each twin panel paints its two y labels in the colour of the line it belongs to, carries no
  legend box and no third axis;
* the second series of the disk and the network panel is dashed and unfilled, so it stands clear of
  the primary series' fill instead of vanishing inside it;
* a run of minutes the node did not write is one run of NaN inside the plotted y-data, sitting
  strictly between the writes that bracket the hole;
* the grid is chosen from the span of the read, not from a constant: a one-hour read keeps every
  minute, a day lands on 5, a week on 30, a month on 2 h — and a day holding four hours of data is
  gridded as those four hours;
* a coarse bucket is the MEAN of the samples in it, computed here from the rows, and a bucket
  nobody wrote stays NaN so a hole is still a break and one band;
* a coarse grid states its resolution in the time panels' titles, and the one-minute grid — the
  control — states nothing;
* every one of the six time panels carries the same ``%H:%M`` ticks, 4 to 6 of them, no rotation,
  and the scatter — whose x axis is players — carries none;
* that run is one shaded band per panel, spanning from the write before the hole to the write after
  it, and no panel carries any text about the gap;
* the unit labels say what was converted: KB per minute for the summed disk read, KB per second
  for the divided network figure, MB for memory, ms for ping;
* an FPS floor above every sample of the window still lies inside the axes, and a server view
  draws it while a node view draws no floor and says nothing about a missing reference;
* the corner note's r is ``np.corrcoef`` over the finite pairs, and the scatter's note is the
  least-squares fit of those pairs;
* the report survives the driver's own types: a read whose numeric columns are ``Decimal`` (as
  psycopg returns PostgreSQL ``numeric``) renders, the network figure is divided into KB/s, and a
  ``None`` among them is a break in the line exactly as an unwritten minute is;
* the saved figure is the theme's background edge to edge;
* an empty read puts the "No data available." sentence on every panel, both twin axes included;
* the render survives an empty read, an all-NaN window, a single sample and an all-zero window.

The ``serverload`` read is faked at the element's seam; the report definition, the element itself
and matplotlib are the real ones.
"""
from __future__ import annotations

import io
import json
import logging
import re
import struct
import types
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest

import discord

import matplotlib.dates as mdates
from matplotlib.collections import PolyCollection
from matplotlib.colors import to_rgba
from matplotlib.patches import Rectangle
from matplotlib.ticker import MaxNLocator
from PIL import Image, ImageColor

from core.report import elements
from core.report.env import ReportEnv

#: The report this suite renders, relative to the repository root.
REPORT = Path('plugins/monitoring/reports/serverload.json')

#: The report's dark palette, verbatim.
DARK = {'fig': '#0e1114', 'ax': '#12161a', 'grid': '#242b31', 'text': '#c9d3dc', 'muted': '#7d8892'}

#: The FPS floor the faked Monitoring config states.
MIN_FPS = 30

LOGGER_NAME = 'report-test'

START = datetime(2026, 12, 9, 8, 0)

#: The minutes nobody wrote: the last write before the hole and the first one after it.
LAST_WRITE = START + timedelta(minutes=19)
NEXT_WRITE = START + timedelta(minutes=26)


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def report_definition() -> dict:
    return json.loads((repo_root() / REPORT).read_text(encoding='utf-8'))


class Monitoring:
    """The plugin config the FPS floor is read from."""

    def __init__(self, config: dict | None = None):
        self.config = config if config is not None else {'thresholds': {'FPS': {'min': MIN_FPS}}}

    def get_config(self, server=None) -> dict:
        return self.config


def bot(*, monitoring: Monitoring | None = None, server_name: str | None = 'SRS-1') -> Any:
    """The member of ``DCSServerBot`` a report element touches."""
    servers = {server_name: object()} if server_name else {}
    cogs = {'Monitoring': monitoring} if monitoring is not None else {}
    return types.SimpleNamespace(log=logging.getLogger(LOGGER_NAME), pool=None, apool=object(),
                                 node=types.SimpleNamespace(name='Node-1'), version='1',
                                 sub_version='0', cogs=cogs, servers=servers)


class Period:
    """The report's period filter, as the command passes it in."""

    def __init__(self, period: str = 'hour'):
        self.period = period

    def filter(self, bot) -> str:
        return '1 = 1'


def env(*, theme: str | None = 'dark', server_name: str | None = 'SRS-1',
        monitoring: Monitoring | None = None) -> ReportEnv:
    report_env = ReportEnv(bot(monitoring=monitoring, server_name=server_name))
    report_env.report = 'serverload.json'
    report_env.embed = discord.Embed(title='Server Load (hour)')
    report_env.params = {'node': 'Node-1', 'server_name': server_name, 'period': Period()}
    if theme is not None:
        report_env.params['theme'] = theme
    return report_env


def graph_for(report_env: ReportEnv) -> elements.Graph:
    """The report's declared ``Graph``, exactly as the JSON states it."""
    definition = report_definition()['elements'][1]
    assert definition['type'] == 'Graph', definition
    return elements.Graph(report_env, **definition['params'])


@pytest.fixture()
def server_load(monkeypatch):
    """The report's declared element with its read replaced, keeping what it drew."""
    import plugins.monitoring.serverstats as module

    answers: dict[str, list[dict]] = {'rows': []}

    async def fake(pool, *, node, period_clause='1 = 1', server_name=None):
        return answers['rows']

    class Recorded(module.ServerLoad):
        """The real element, plus a snapshot taken while its figure still exists."""

        axes_drawn: list = []
        figure_axes: list = []
        figure = None
        grid: int = 0

        async def render(self, node: str, period, server_name: str | None = None):
            await super().render(node=node, period=period, server_name=server_name)
            figure = self.env.figure
            assert figure is not None, "the figure was closed before it could be inspected"
            type(self).axes_drawn = list(self.axes)
            type(self).figure_axes = list(figure.axes)
            type(self).figure = figure
            type(self).grid = self.resolution

    monkeypatch.setattr(module, 'ServerLoad', Recorded)
    monkeypatch.setattr(module.stats_read, 'server_load', fake)
    return Recorded, answers


def sample(minute: int) -> dict:
    """One minute of the read: players, the two correlation partners, memory, I/O and ping."""
    players = 10.0 + minute % 20
    return {
        'time': START + timedelta(minutes=minute),
        'users': players,
        'cpu': 8.0 + 1.2 * players,
        'mem_paged': 500.0 + minute,
        'mem_ram': 2000.0 + 10.0 * minute,
        'read': 100.0 + 5.0 * minute,
        'write': 40.0 + minute,
        # the read states network in bytes per second; the panel states KB per second
        'sent': (100.0 + 3.0 * minute) * 1024.0,
        'recv': (50.0 + 2.0 * minute) * 1024.0,
        'fps': 100.0 - players,
        'ping': 40.0 + minute % 7,
    }


def samples(count: int = 60, *, skip_hole: bool = True, **overrides) -> list[dict]:
    out = []
    for minute in range(count):
        if skip_hole and 20 <= minute <= 25:
            continue
        row = sample(minute)
        row.update(overrides)
        out.append(row)
    return out


#: The read columns that carry a number, as the frame names them.
NUMERIC = ('users', 'cpu', 'fps', 'mem_ram', 'mem_paged', 'read', 'write', 'sent', 'recv', 'ping')


def decimal_sample(minute: int, *, missing: tuple[str, ...] = ()) -> dict:
    """One minute as psycopg hands it back: every numeric column a ``Decimal``.

    A PostgreSQL ``numeric`` column arrives as ``Decimal``; a column with no value arrives as
    ``None``. Both types are the driver's, never a float the fake promoted.
    """
    row = sample(minute)
    for key in NUMERIC:
        value = row[key]
        row[key] = None if value is None or key in missing else Decimal(repr(value))
    return row


def decimal_samples(count: int = 60, *, skip_hole: bool = True,
                    missing: dict[int, tuple[str, ...]] | None = None) -> list[dict]:
    """``samples()`` with every numeric column a ``Decimal``.

    *missing* maps a minute to the read columns the driver returned as ``None``.
    """
    out = []
    for minute in range(count):
        if skip_hole and 20 <= minute <= 25:
            continue
        out.append(decimal_sample(minute, missing=(missing or {}).get(minute, ())))
    return out


def frame_of(rows: list[dict]):
    import plugins.monitoring.serverstats as module

    return module.ServerLoad.series(rows)


def long_samples(minutes: int, *, hole: tuple[int, int] | None = None) -> list[dict]:
    """A read of *minutes* rows, one a minute, without the minutes *hole* names."""
    out = []
    for minute in range(minutes):
        if hole is not None and hole[0] <= minute <= hole[1]:
            continue
        out.append(sample(minute))
    return out


def texts_of(ax) -> list[str]:
    return [text.get_text() for text in ax.texts]


def gap_words_of(ax) -> list[str]:
    """Every text on *ax* that says in words what the band already shows."""
    return [text for text in texts_of(ax) if 'no data' in text.lower()]


def twin_of(figure_axes: list, panels: list, ax, ylabel: str):
    """The twin axis beside *ax*: the figure's axes that are not one of the declared panels."""
    return next(candidate for candidate in figure_axes
                if candidate is not ax and candidate not in panels
                and candidate.get_ylabel() == ylabel)


def twins_of(figure_axes: list, panels: list) -> list:
    """The axes of the figure that are not one of the declared panels."""
    return [candidate for candidate in figure_axes if candidate not in panels]


def twins_of_axis(figure_axes: list, panels: list, ax) -> list:
    """The twin axes sharing *ax*'s x axis, so a series on the second axis belongs to *ax*."""
    return [candidate for candidate in twins_of(figure_axes, panels)
            if ax.get_shared_x_axes().joined(ax, candidate)]


def corner_pixel(data: bytes) -> tuple[int, int, int]:
    image = Image.open(io.BytesIO(data)).convert('RGB')
    return cast(tuple[int, int, int], image.getpixel((0, 0)))


# ═══════════════════════════════════════════════════ 1. nine axes, seven titles


@pytest.mark.asyncio
async def test_the_figure_has_seven_panels_and_two_twin_axes(server_load):
    """``twinx`` is a SECOND axes: nine axes are seven panels plus the two correlation twins."""
    ServerLoad, answers = server_load
    answers['rows'] = samples()
    await graph_for(env()).render()

    assert len(ServerLoad.figure_axes) == 9, f"the figure carries {len(ServerLoad.figure_axes)} axes"
    assert len(ServerLoad.axes_drawn) == 7, len(ServerLoad.axes_drawn)


@pytest.mark.asyncio
async def test_every_panel_title_is_the_declared_one(server_load):
    """The titles name the series drawn: no player-only panel, no invented name.

    The declaration is the one statement of a title; the paint must be what reads it.
    """
    ServerLoad, answers = server_load
    answers['rows'] = samples()
    await graph_for(env()).render()

    declared = [title for _, title in ServerLoad.PANELS]
    assert len(set(declared)) == len(declared), f"a title is declared twice: {declared}"
    titles = [ax.get_title(loc='left') for ax in ServerLoad.axes_drawn]
    assert titles == declared, (titles, declared)
    for index, ax in enumerate(ServerLoad.axes_drawn):
        assert ax.get_title(loc='center') == '', f"panel {index} draws a second, centred title"


@pytest.mark.asyncio
async def test_each_panel_draws_the_primary_series_it_declares(server_load):
    """``PANELS`` is what the paint reads: the declared column is the panel's own series."""
    ServerLoad, answers = server_load
    rows = samples()
    answers['rows'] = rows
    await graph_for(env()).render()

    frame = frame_of(rows)
    assert frame is not None
    # the element converts the network figure before painting it, so the declaration is matched
    # against the same units
    frame['Sent'] = frame['Sent'] / 1024.0
    frame['Recv'] = frame['Recv'] / 1024.0
    for index, (column, title) in enumerate(ServerLoad.PANELS):
        declared = frame[ServerLoad.COLUMNS[column]].to_numpy(dtype=float)
        present = np.isfinite(declared)
        ax = ServerLoad.axes_drawn[index]
        if index == 6:
            # the scatter draws the players count on x and the declared column on y
            players = frame['Players'].to_numpy(dtype=float)
            pair = np.isfinite(players) & present
            dots = np.asarray(ax.collections[0].get_offsets(), dtype=float)
            assert np.allclose(np.sort(dots[:, 1]), np.sort(declared[pair])), title
            continue
        drawn = np.asarray(ax.lines[0].get_ydata(), dtype=float)
        assert drawn.shape == declared.shape, title
        assert np.allclose(drawn[present], declared[present]), title


def test_the_report_definition_declares_one_row_per_panel():
    """The JSON is what decides how many axes exist; a missing row would drop a panel silently."""
    import plugins.monitoring.serverstats as module

    params = report_definition()['elements'][1]['params']
    panels = module.ServerLoad.PANELS
    assert params['cols'] == 1
    assert params['rows'] == len(panels) == 7, (params['rows'], len(panels))
    rows = [entry['row'] for entry in params['elements'][0]['params']]
    assert rows == list(range(7)), rows


@pytest.mark.asyncio
async def test_no_drawn_panel_plots_players_alone(server_load):
    """Players are read off the correlation panels and the scatter; a players panel is not drawn.

    The pin reads the drawing, not the declaration: a panel that draws the players count must
    carry a second series beside it, so adding a players-only panel turns this red even when
    ``PANELS`` is left clean.
    """
    ServerLoad, answers = server_load
    rows = samples()
    answers['rows'] = rows
    await graph_for(env()).render()

    frame = frame_of(rows)
    assert frame is not None
    players = frame['Players'].to_numpy(dtype=float)
    present = np.isfinite(players)
    titles = [ax.get_title(loc='left') for ax in ServerLoad.axes_drawn]
    assert 'Players' not in titles, titles

    def is_players(series) -> bool:
        return series.shape == players.shape and np.allclose(series[present], players[present])

    for index, ax in enumerate(ServerLoad.axes_drawn):
        series = [np.asarray(line.get_ydata(), dtype=float) for line in ax.lines]
        for twin in twins_of_axis(ServerLoad.figure_axes, ServerLoad.axes_drawn, ax):
            series += [np.asarray(line.get_ydata(), dtype=float) for line in twin.lines]
        if not any(is_players(candidate) for candidate in series):
            continue
        assert any(not is_players(candidate) for candidate in series), (
            f"panel {index} ({titles[index]}) draws the players count on its own")


# ═══════════════════════════════════════════════════ 2. the correlation pair


def test_the_only_integer_axis_is_the_players_count():
    """CPU is a percentage, so it is not a count: only the players axis ticks as integers."""
    import plugins.monitoring.serverstats as module

    assert module.ServerLoad.COUNT_PANELS == frozenset({'users'}), (
        module.ServerLoad.COUNT_PANELS)


@pytest.mark.asyncio
@pytest.mark.parametrize('peak', [2.17, 0.37])
async def test_the_cpu_axis_is_fitted_by_its_own_call_and_its_ticks_resolve_that_range(
        server_load, peak):
    """The CPU twin axis is fitted to its own peak, and its ticks resolve that range.

    A percentage axis spanning a couple of percent is legitimately ticked at whole percents, and
    one spanning a fraction of a percent at fractions of one: which step the locator picks is
    matplotlib's choice for the panel's height, so the pin states what the ticks must DO — stay
    inside the fitted range, split it into at least two bands, and reach its top — instead of
    naming a step. A *peak* below one is the case a locator forced to integers cannot tick at all.
    """
    ServerLoad, answers = server_load
    answers['rows'] = samples(cpu=peak)
    await graph_for(env()).render()

    right = twin_of(ServerLoad.figure_axes, ServerLoad.axes_drawn, ServerLoad.axes_drawn[0],
                    'CPU %')
    plotted = np.asarray(right.lines[0].get_ydata(), dtype=float)
    top = float(np.nanmax(plotted)) * 1.12
    assert top == pytest.approx(peak * 1.12), top
    assert right.get_ylim() == pytest.approx((0.0, top)), right.get_ylim()

    locator = right.yaxis.get_major_locator()
    assert not getattr(locator, '_integer', False), locator

    ticks = np.unique(np.asarray(right.get_yticks(), dtype=float))
    inside = ticks[(ticks >= 0.0) & (ticks <= top)]
    assert inside.size >= 2, (inside, ticks)
    interval = float(np.min(np.diff(inside)))
    assert interval > 0.0, ticks
    # a step no finer than half the range would leave one band: the ticks would not describe it
    assert interval <= top / 2.0, (interval, top, ticks)
    # and the ticks must reach the top: those stuck at the low end say nothing about the peak
    assert inside[-1] >= top - interval, (inside, top, ticks)


@pytest.mark.asyncio
async def test_a_node_view_cpu_above_one_hundred_is_drawn_in_full(server_load):
    """The node view sums CPU across servers: a sample above 100 is scaled to, never clipped."""
    ServerLoad, answers = server_load
    answers['rows'] = samples(cpu=137.4)
    await graph_for(env(server_name=None)).render()

    right = twin_of(ServerLoad.figure_axes, ServerLoad.axes_drawn, ServerLoad.axes_drawn[0],
                    'CPU %')
    plotted = np.asarray(right.lines[0].get_ydata(), dtype=float)
    present = np.isfinite(plotted)
    peak = float(plotted[present].max())
    assert peak > 100.0, peak
    assert right.get_ylim()[1] > peak, (peak, right.get_ylim())
    assert np.all(plotted[present] <= right.get_ylim()[1]), "the summed CPU line leaves the axes"
    scatter = ServerLoad.axes_drawn[6]
    assert scatter.get_ylim()[1] > peak, (peak, scatter.get_ylim())


@pytest.mark.asyncio
async def test_the_twin_panels_paint_each_label_in_its_line_colour(server_load):
    """No legend box: the axis label and its ticks carry the identity of the series."""
    ServerLoad, answers = server_load
    answers['rows'] = samples()
    await graph_for(env()).render()

    colours = ServerLoad.COLOURS
    for index, other_label, other_colour in ((0, 'CPU %', colours['cpu']),
                                             (1, 'FPS', colours['fps'])):
        ax = ServerLoad.axes_drawn[index]
        right = twin_of(ServerLoad.figure_axes, ServerLoad.axes_drawn, ax, other_label)
        assert ax.get_ylabel() == 'players', index
        assert ax.yaxis.label.get_color() == colours['users'], index
        assert right.yaxis.label.get_color() == other_colour, index
        assert right.yaxis.get_ticklabels()[0].get_color() == other_colour, index
        assert ax.get_legend() is None, f"panel {index} carries a legend box"
        assert right.get_legend() is None, f"panel {index} carries a legend box"


@pytest.mark.asyncio
async def test_the_correlation_note_states_the_coefficient(server_load):
    """r is the Pearson coefficient of the finite pairs, and the note is the only corner text."""
    ServerLoad, answers = server_load
    rows = samples()
    answers['rows'] = rows
    await graph_for(env()).render()

    frame = frame_of(rows)
    assert frame is not None
    players = frame['Players'].to_numpy(dtype=float)
    for index, column, unit in ((0, 'CPU', '%'), (1, 'FPS', 'fps')):
        other = frame[column].to_numpy(dtype=float)
        pair = np.isfinite(players) & np.isfinite(other)
        expected = float(np.corrcoef(players[pair], other[pair])[0, 1])
        notes = [text for text in texts_of(ServerLoad.axes_drawn[index])
                 if text.startswith('avg ')]
        assert len(notes) == 1, texts_of(ServerLoad.axes_drawn[index])
        separator = '' if unit == '%' else ' '
        assert f'avg {other[pair].mean():.1f}{separator}{unit}' in notes[0], notes
        assert f'avg players {players[pair].mean():.1f}' in notes[0], notes
        assert f'r = {expected:.2f}' in notes[0], (notes[0], expected)


@pytest.mark.asyncio
async def test_the_fps_floor_is_a_reference_inside_the_axes(server_load):
    """A floor above every sample is still drawn inside the axes, beside the line."""
    ServerLoad, answers = server_load
    answers['rows'] = samples(fps=12.0)
    await graph_for(env()).render()

    right = twin_of(ServerLoad.figure_axes, ServerLoad.axes_drawn, ServerLoad.axes_drawn[1], 'FPS')
    assert right.get_ylim()[1] > MIN_FPS, right.get_ylim()
    floors = [line for line in right.lines
              if np.allclose(np.asarray(line.get_ydata(), dtype=float), MIN_FPS)]
    assert len(floors) == 1, f"the FPS floor is not drawn: {len(right.lines)} lines"
    assert floors[0].get_linestyle() == '--', floors[0].get_linestyle()
    notes = [text for text in texts_of(right) if text.startswith('min FPS')]
    assert notes == [f'min FPS {MIN_FPS}'], texts_of(right)


@pytest.mark.asyncio
async def test_a_node_view_draws_no_fps_floor_and_says_nothing_about_one(server_load):
    """A node covers several servers: there is no single FPS config, so no invented line and no
    note beside it. The panel is silent about the reference it does not have."""
    ServerLoad, answers = server_load
    answers['rows'] = samples()
    await graph_for(env(server_name=None)).render()

    right = twin_of(ServerLoad.figure_axes, ServerLoad.axes_drawn, ServerLoad.axes_drawn[1], 'FPS')
    # the only line on the second axis is the FPS series itself: no floor at any value is drawn
    assert len(right.lines) == 1, f"a node view drew {len(right.lines) - 1} reference line(s)"
    for axis in (ServerLoad.axes_drawn[1], right):
        texts = texts_of(axis)
        assert not [text for text in texts
                    if 'min fps' in text.lower() or 'node view' in text.lower()], texts


@pytest.mark.asyncio
async def test_a_server_view_draws_the_floor_at_its_configured_value(server_load):
    """The floor is the plugin's configured threshold, not a baked-in constant."""
    ServerLoad, answers = server_load
    answers['rows'] = samples(fps=12.0)
    configured = 45.0
    await graph_for(env(monitoring=Monitoring(
        {'thresholds': {'FPS': {'min': configured}}}))).render()

    right = twin_of(ServerLoad.figure_axes, ServerLoad.axes_drawn, ServerLoad.axes_drawn[1], 'FPS')
    floors = [line for line in right.lines
              if np.allclose(np.asarray(line.get_ydata(), dtype=float), configured)]
    assert len(floors) == 1, f"the configured floor {configured} is not drawn"
    assert floors[0].get_linestyle() == '--', floors[0].get_linestyle()
    notes = [text for text in texts_of(right) if text.startswith('min FPS')]
    assert notes == [f'min FPS {configured:.0f}'], notes


@pytest.mark.asyncio
async def test_the_scatter_fit_is_the_least_squares_line(server_load):
    """The note is the fit of the finite pairs, not a hardcoded string."""
    ServerLoad, answers = server_load
    rows = samples()
    answers['rows'] = rows
    await graph_for(env()).render()

    frame = frame_of(rows)
    assert frame is not None
    players = frame['Players'].to_numpy(dtype=float)
    cpu = frame['CPU'].to_numpy(dtype=float)
    pair = np.isfinite(players) & np.isfinite(cpu)
    slope, intercept = np.polyfit(players[pair], cpu[pair], 1)
    correlation = float(np.corrcoef(players[pair], cpu[pair])[0, 1])
    scatter = ServerLoad.axes_drawn[6]
    notes = [text for text in texts_of(scatter) if text.startswith('y = ')]
    assert notes == [f'y = {slope:.2f} x + {intercept:.1f}  ·  r = {correlation:.2f}'], notes
    assert scatter.get_xlabel() == 'players', scatter.get_xlabel()
    ticks = np.asarray(scatter.get_xticks(), dtype=float)
    assert ticks.size and np.allclose(ticks, np.round(ticks)), ticks


# ═══════════════════════════════════════════════════ 3. the shared clock and the stacked area


@pytest.mark.asyncio
async def test_every_time_panel_carries_the_same_clock(server_load):
    """The clock is read on all six time panels, at the same instants: a minute follows down."""
    ServerLoad, answers = server_load
    answers['rows'] = samples()
    report_env = env()
    await graph_for(report_env).render()
    ServerLoad.figure.canvas.draw()

    positions = None
    for position in sorted(ServerLoad.CLOCK_PANELS):
        ax = ServerLoad.axes_drawn[position]
        ticks = np.asarray(ax.get_xticks(), dtype=float)
        assert 2 <= ticks.size, f"panel {position} carries {ticks.size} clock ticks"
        assert ticks.size <= 6, f"panel {position} carries {ticks.size} clock ticks"
        labels = [text.get_text() for text in ax.get_xticklabels() if text.get_text()]
        assert labels, f"panel {position} carries no clock label"
        assert all(re.fullmatch(r'\d{2}:\d{2}', label) for label in labels), labels
        assert all(text.get_rotation() == 0 for text in ax.get_xticklabels() if text.get_text())
        if positions is None:
            positions = ticks
        assert np.array_equal(ticks, positions), f"panel {position} ticks elsewhere: {ticks}"
    assert positions is not None and positions.size >= 2

    scatter = ServerLoad.axes_drawn[6]
    assert isinstance(scatter.xaxis.get_major_locator(), MaxNLocator), (
        scatter.xaxis.get_major_locator())
    scatter_labels = [text.get_text() for text in scatter.get_xticklabels() if text.get_text()]
    assert not [label for label in scatter_labels
                if re.fullmatch(r'\d{2}:\d{2}', label)], scatter_labels


@pytest.mark.asyncio
async def test_memory_is_a_stack_with_both_top_edges_and_maxima(server_load):
    """Memory is one stacked area with the RAM edge and the RAM+paged edge drawn over it."""
    ServerLoad, answers = server_load
    rows = samples()
    answers['rows'] = rows
    await graph_for(env()).render()

    frame = frame_of(rows)
    assert frame is not None
    ax = ServerLoad.axes_drawn[2]
    assert len(ax.lines) == 2, len(ax.lines)
    stack = [collection for collection in ax.collections
             if isinstance(collection, PolyCollection)]
    assert len(stack) == 2, len(stack)
    ram = frame['RAM'].to_numpy(dtype=float)
    paged = frame['Paged'].to_numpy(dtype=float)
    assert np.allclose(np.asarray(ax.lines[0].get_ydata(), dtype=float)[np.isfinite(ram)], ram[
        np.isfinite(ram)])
    assert np.allclose(np.asarray(ax.lines[1].get_ydata(), dtype=float)[np.isfinite(ram)],
                       (ram + paged)[np.isfinite(ram)])
    legend = ax.get_legend()
    assert legend is not None
    labels = [text.get_text() for text in legend.get_texts()]
    assert labels == [f'RAM (max {np.nanmax(ram):.0f} MB)',
                      f'Paged (max {np.nanmax(paged):.0f} MB)'], labels


# ═══════════════════════════════════════════════════ 4. the secondary series


@pytest.mark.asyncio
async def test_the_secondary_flow_series_is_dashed_and_unfilled(server_load):
    """A second fill vanishes into the first: write and recv are lines only."""
    ServerLoad, answers = server_load
    answers['rows'] = samples()
    await graph_for(env()).render()

    for index, primary_colour in ((3, ServerLoad.COLOURS['read']),
                                  (4, ServerLoad.COLOURS['sent'])):
        ax = ServerLoad.axes_drawn[index]
        primary, secondary = ax.lines[0], ax.lines[1]
        assert primary.get_linestyle() == '-', (index, primary.get_linestyle())
        assert secondary.get_linestyle() == '--', (index, secondary.get_linestyle())
        fills = [collection for collection in ax.collections
                 if isinstance(collection, PolyCollection)
                 and collection.get_alpha() is not None]
        assert len(fills) == 1, f"panel {index} carries {len(fills)} fills"
        assert tuple(fills[0].get_facecolor()[0]) == pytest.approx(to_rgba(primary_colour, 0.22)), index


@pytest.mark.asyncio
async def test_the_flow_panels_peak_note_is_the_base_reference(server_load):
    """One implementation of the peak note: the base's, whose text is ``peak <value>``."""
    ServerLoad, answers = server_load
    rows = samples()
    answers['rows'] = rows
    await graph_for(env()).render()

    frame = frame_of(rows)
    assert frame is not None
    for index, column in ((3, 'Read'), (4, 'Sent')):
        values = frame[column].to_numpy(dtype=float)
        if column == 'Sent':
            # the element states the network figure in KB/s
            values = values / 1024.0
        present = np.isfinite(values)
        expected = f'peak {ServerLoad.number(float(values[present].max()))}'
        notes = [text for text in texts_of(ServerLoad.axes_drawn[index])
                 if text.startswith('peak')]
        assert notes == [expected], (notes, expected)


@pytest.mark.asyncio
async def test_the_units_match_the_aggregation(server_load):
    """The disk figure is summed per minute, the network figure averaged per second."""
    ServerLoad, answers = server_load
    rows = samples()
    answers['rows'] = rows
    await graph_for(env()).render()

    labels = [ax.get_ylabel() for ax in ServerLoad.axes_drawn]
    assert labels[2] == 'MB', labels
    assert labels[3] == 'KB/min', labels
    assert labels[4] == 'KB/s', labels
    assert labels[5] == 'ms', labels
    sent = ServerLoad.axes_drawn[4].lines[0]
    plotted = np.asarray(sent.get_ydata(), dtype=float)
    raw = np.asarray([row['sent'] for row in rows], dtype=float)
    written = np.asarray([row['sent'] / 1024.0 for row in rows], dtype=float)
    frame = frame_of(rows)
    assert frame is not None
    pair = np.isfinite(frame['Sent'].to_numpy(dtype=float))
    # the plotted figure is the converted value, not the read's bytes per second
    assert np.allclose(plotted[pair], written), (plotted[pair][:3], written[:3])
    assert not np.allclose(plotted[pair], raw), "the network figure was not converted"
    legends = [ax.get_legend() for ax in (ServerLoad.axes_drawn[3], ServerLoad.axes_drawn[4])]
    assert all(legend is not None for legend in legends)
    read_labels = [text.get_text() for text in legends[0].get_texts()]
    assert read_labels[0].startswith('Read (avg '), read_labels
    assert read_labels[1].startswith('Write (avg '), read_labels


# ═══════════════════════════════════════════════════ 4. a hole is a break and a band


@pytest.mark.asyncio
async def test_a_missing_minute_is_a_nan_inside_the_plotted_line(server_load):
    """The line breaks over a minute nobody wrote, it is never drawn straight across it."""
    ServerLoad, answers = server_load
    rows = samples()
    answers['rows'] = rows
    await graph_for(env()).render()

    frame = frame_of(rows)
    assert frame is not None
    frame_missing = np.flatnonzero(frame['Players'].isna().to_numpy())
    assert frame_missing.size == 6, f"the hole is {frame_missing.size} minutes, not 6"

    for index, ax in enumerate(ServerLoad.axes_drawn[:6]):
        ydata = np.asarray(ax.lines[0].get_ydata(), dtype=float)
        missing = np.flatnonzero(np.isnan(ydata))
        assert np.array_equal(missing, frame_missing), (index, missing, frame_missing)
        assert missing[0] > 0 and missing[-1] < ydata.size - 1, f"panel {index}'s NaN is at an end"
        for position in missing:
            assert LAST_WRITE < frame.index[position] < NEXT_WRITE, frame.index[position]

    scatter = ServerLoad.axes_drawn[6]
    pair = np.isfinite(frame['Players'].to_numpy(dtype=float)) & np.isfinite(
        frame['CPU'].to_numpy(dtype=float))
    dots = scatter.collections[0].get_offsets()
    assert len(dots) == int(pair.sum()), (len(dots), int(pair.sum()))


@pytest.mark.asyncio
async def test_a_run_of_missing_minutes_is_one_band_and_no_gap_words(server_load):
    """On a flat panel a break is invisible: the band is what shows the node went silent.

    The shading is the whole statement, so no panel may carry a word about the gap — this pin
    turns red the moment one is printed again, on any panel or either twin axis.
    """
    ServerLoad, answers = server_load
    answers['rows'] = samples()
    await graph_for(env()).render()

    start = mdates.date2num(LAST_WRITE)
    end = mdates.date2num(NEXT_WRITE)
    for index, ax in enumerate(ServerLoad.axes_drawn[:6]):
        bands = [patch for patch in ax.patches if isinstance(patch, Rectangle)]
        assert len(bands) == 1, f"panel {index} bands {len(bands)} runs"
        # the band reaches the writes on both sides, so its span is the six minutes of silence
        assert bands[0].get_x() == pytest.approx(start), index
        assert bands[0].get_width() == pytest.approx(end - start), index
        assert bands[0].get_alpha() == pytest.approx(0.10), index
        assert bands[0].get_facecolor() == pytest.approx(to_rgba(DARK['muted'], 0.10)), index
    for index, ax in enumerate(ServerLoad.figure_axes):
        assert not gap_words_of(ax), f"axis {index} labels the gap: {texts_of(ax)}"


# ═══════════════════════════════════════════════════ 5. the driver's types


@pytest.mark.asyncio
async def test_a_decimal_read_plots_the_network_divided_by_1024(server_load, caplog):
    """``numeric`` arrives as ``Decimal``: the division into KB/s must survive the real type.

    The pin reads the artist's y data, so a figure that was saved with the division skipped —
    or one whose render was swallowed into seven blank axes — cannot pass it.
    """
    ServerLoad, answers = server_load
    rows = decimal_samples()
    answers['rows'] = rows
    assert all(isinstance(row['sent'], Decimal) for row in rows), rows[0]['sent']

    with caplog.at_level(logging.ERROR, logger=LOGGER_NAME):
        await graph_for(env()).render()

    assert 'Error in Graph' not in caplog.text, caplog.text
    ax = ServerLoad.axes_drawn[4]
    plotted = np.asarray(ax.lines[0].get_ydata(), dtype=float)
    present = np.isfinite(plotted)
    written = [float(row['sent']) / 1024.0 for row in rows]
    assert present.sum() == len(rows), (int(present.sum()), len(rows))
    assert np.allclose(plotted[present], written), (plotted[present][:3], written[:3])
    assert ax.get_ylabel() == 'KB/s', ax.get_ylabel()
    recv = np.asarray(ax.lines[1].get_ydata(), dtype=float)
    assert np.allclose(recv[present], [float(row['recv']) / 1024.0 for row in rows])


@pytest.mark.asyncio
async def test_a_none_among_the_decimals_breaks_the_line_and_bands_it(server_load, caplog):
    """A ``None`` beside the Decimals is a missing sample: a NaN, a break and a band."""
    ServerLoad, answers = server_load
    rows = decimal_samples(missing={30: ('sent',)})
    answers['rows'] = rows
    assert any(row['sent'] is None for row in rows)

    with caplog.at_level(logging.ERROR, logger=LOGGER_NAME):
        await graph_for(env()).render()

    assert 'Error in Graph' not in caplog.text, caplog.text
    ax = ServerLoad.axes_drawn[4]
    plotted = np.asarray(ax.lines[0].get_ydata(), dtype=float)
    missing = np.flatnonzero(np.isnan(plotted))
    # the six unwritten minutes, plus the minute whose average the driver returned as None
    assert np.array_equal(missing, np.array(list(range(20, 26)) + [30])), missing
    bands = [patch for patch in ax.patches if isinstance(patch, Rectangle)]
    assert len(bands) == 2, f"the None is not banded: {len(bands)} bands"


@pytest.mark.asyncio
async def test_a_decimal_read_of_every_numeric_column_renders_the_element(server_load, caplog):
    """The whole element, not only the two divided columns: every numeric column is converted."""
    ServerLoad, answers = server_load
    rows = decimal_samples(skip_hole=False)
    answers['rows'] = rows
    for key in NUMERIC:
        assert isinstance(rows[0][key], Decimal), (key, rows[0][key])

    with caplog.at_level(logging.ERROR, logger=LOGGER_NAME):
        await graph_for(env()).render()

    assert 'Error in Graph' not in caplog.text, caplog.text
    declared = [title for _, title in ServerLoad.PANELS]
    titles = [ax.get_title(loc='left') for ax in ServerLoad.axes_drawn]
    assert titles == declared, (titles, declared)
    for index, ax in enumerate(ServerLoad.axes_drawn[:6]):
        plotted = np.asarray(ax.lines[0].get_ydata(), dtype=float)
        assert np.all(np.isfinite(plotted)), f"panel {index} ({titles[index]}) has a gap"
        assert np.any(plotted != 0.0), f"panel {index} ({titles[index]}) plots nothing"
    dots = np.asarray(ServerLoad.axes_drawn[6].collections[0].get_offsets(), dtype=float)
    assert dots.shape == (len(rows), 2), dots.shape


# ═══════════════════════════════════════════════════ 6. the empty state and the theme


@pytest.mark.asyncio
async def test_no_rows_puts_the_sentence_on_every_panel(server_load):
    """An empty read leaves every panel — both twin axes included — on the empty state."""
    ServerLoad, answers = server_load
    answers['rows'] = []
    await graph_for(env()).render()

    figure_axes = ServerLoad.figure_axes
    assert len(figure_axes) == 9, len(figure_axes)
    for index, ax in enumerate(ServerLoad.axes_drawn):
        assert 'No data available.' in texts_of(ax), f"panel {index} carries {texts_of(ax)}"
    twins = twins_of(figure_axes, ServerLoad.axes_drawn)
    assert len(twins) == 2, len(twins)
    for axis in twins:
        assert 'No data available.' in texts_of(axis), texts_of(axis)


@pytest.mark.asyncio
async def test_the_saved_png_is_the_theme_colour_edge_to_edge(server_load):
    """``bbox_inches='tight'`` pads the canvas: a white pad on a dark figure is a visible frame."""
    ServerLoad, answers = server_load
    answers['rows'] = samples()

    report_env = env()
    await graph_for(report_env).render()
    data = report_env.buffer.getvalue()
    assert data[:8] == b'\x89PNG\r\n\x1a\n', "the buffer is not a PNG"
    width, height = struct.unpack('>II', data[16:24])
    print(f"ServerLoad-report-real.png {width}x{height} px, {len(data)} bytes")
    assert corner_pixel(data) == ImageColor.getrgb(DARK['fig']), corner_pixel(data)
    report_env.buffer.close()


# ═══════════════════════════════════════════════════ 6. the render never raises


@pytest.mark.asyncio
@pytest.mark.parametrize('rows', [
    [],
    [dict(sample(0), users=None, cpu=None, mem_paged=None, mem_ram=None, read=None,
          write=None, sent=None, recv=None, fps=None, ping=None)],
    [sample(0)],
    [dict(sample(minute), users=0.0, cpu=0.0, fps=0.0, mem_paged=0.0, mem_ram=0.0, read=0.0,
          write=0.0, sent=0.0, recv=0.0, ping=0.0) for minute in range(30)],
], ids=['zero rows', 'all-nan window', 'single sample', 'all-zero window'])
async def test_the_render_survives_a_degenerate_window(server_load, rows):
    """A missing period, a silent one, one sample and an idle one must all render."""
    ServerLoad, answers = server_load
    answers['rows'] = rows
    report_env = env()
    await graph_for(report_env).render()
    assert report_env.buffer is not None
    assert report_env.buffer.getvalue()[:8] == b'\x89PNG\r\n\x1a\n'
    report_env.buffer.close()


# ═══════════════════════════════════════════════════ 7. the sampling grid of the span


def test_the_grid_grows_with_the_span_of_the_read():
    """The step is the smallest of the ladder leaving at most 360 points: hour, day, week, month.

    The ladder is asserted, not a pixel: 1 min stays 1 min, a day lands on 5, a week on 30 and a
    month on 2 h.
    """
    import plugins.monitoring.serverstats as module

    projected = module.ServerLoad.sampling_step
    assert projected(long_samples(60)) == 1, "a one-hour read left the minute grid"
    assert projected(long_samples(1440)) == 5, "a day read did not land on 5 min"
    assert projected(long_samples(10080)) == 30, "a week read did not land on 30 min"
    assert projected(long_samples(43200)) == 120, "a month read did not land on 2 h"


def test_the_ladder_is_the_declared_one():
    """The ladder is fixed and ascending: no step is chosen from a constant or from the period."""
    import plugins.monitoring.serverstats as module

    assert module.ServerLoad.SAMPLE_LADDER == (1, 2, 5, 10, 15, 30, 60, 120, 360, 720)
    assert module.ServerLoad.TARGET_POINTS == 360


@pytest.mark.asyncio
async def test_a_one_hour_read_keeps_every_minute(server_load):
    """The control: an hour of minutes is drawn on the minute grid, sample for sample."""
    ServerLoad, answers = server_load
    rows = long_samples(60)
    answers['rows'] = rows
    await graph_for(env()).render()

    assert ServerLoad.grid == 1, ServerLoad.grid
    for index, ax in enumerate(ServerLoad.axes_drawn[:6]):
        plotted = np.asarray(ax.lines[0].get_ydata(), dtype=float)
        assert plotted.size == len(rows), (index, plotted.size, len(rows))
    players = np.asarray(ServerLoad.axes_drawn[0].lines[0].get_ydata(), dtype=float)
    assert np.allclose(players, [row['users'] for row in rows])


@pytest.mark.asyncio
async def test_a_day_read_is_drawn_on_the_five_minute_mean(server_load):
    """A day is 288 points, each the MEAN of its five minutes — computed here from the rows."""
    ServerLoad, answers = server_load
    rows = long_samples(1440)
    answers['rows'] = rows
    await graph_for(env()).render()

    assert ServerLoad.grid == 5, ServerLoad.grid
    ax = ServerLoad.axes_drawn[0]
    plotted = np.asarray(ax.lines[0].get_ydata(), dtype=float)
    assert plotted.size == 288, plotted.size
    expected = [np.mean([row['users'] for row in rows[start:start + 5]])
                for start in range(0, len(rows), 5)]
    assert len(expected) == plotted.size, (len(expected), plotted.size)
    assert np.allclose(plotted, expected), (plotted[:3], expected[:3])
    summed = [np.sum([row['users'] for row in rows[start:start + 5]])
              for start in range(0, len(rows), 5)]
    assert not np.allclose(plotted, summed), "the bucket was summed, not averaged"

    # the network figure is a per-second rate: it is divided, then averaged, never summed
    sent = np.asarray(ServerLoad.axes_drawn[4].lines[0].get_ydata(), dtype=float)
    written = [np.mean([row['sent'] / 1024.0 for row in rows[start:start + 5]])
               for start in range(0, len(rows), 5)]
    assert np.allclose(sent, written), (sent[:3], written[:3])
    assert ServerLoad.axes_drawn[4].get_ylabel() == 'KB/s'


@pytest.mark.asyncio
async def test_the_span_of_the_read_decides_the_grid_not_the_period_label(server_load):
    """A day that holds four hours is gridded as four hours, though the period says day."""
    ServerLoad, answers = server_load
    rows = long_samples(240)
    answers['rows'] = rows
    report_env = env()
    report_env.params['period'] = Period('day')
    await graph_for(report_env).render()

    assert ServerLoad.grid == 1, ServerLoad.grid
    plotted = np.asarray(ServerLoad.axes_drawn[0].lines[0].get_ydata(), dtype=float)
    assert plotted.size == len(rows), (plotted.size, len(rows))


@pytest.mark.asyncio
async def test_a_coarse_grid_states_its_resolution_in_the_time_panel_titles(server_load):
    """A mean over a coarser grid is stated; the one-minute control is left plain."""
    ServerLoad, answers = server_load
    answers['rows'] = long_samples(1440)
    await graph_for(env()).render()

    declared = [title for _, title in ServerLoad.PANELS]
    titles = [ax.get_title(loc='left') for ax in ServerLoad.axes_drawn]
    assert titles[:6] == [f'{title} (5 min mean)' for title in declared[:6]], titles
    assert titles[6] == declared[6], titles

    answers['rows'] = long_samples(60)
    await graph_for(env()).render()
    titles = [ax.get_title(loc='left') for ax in ServerLoad.axes_drawn]
    assert titles == declared, titles


@pytest.mark.asyncio
async def test_a_day_with_an_hour_of_silence_keeps_it_a_nan_and_one_band(server_load):
    """The bucketing must not fill a hole: the buckets inside it stay NaN, one band covers it."""
    ServerLoad, answers = server_load
    rows = long_samples(1440, hole=(600, 659))
    answers['rows'] = rows
    await graph_for(env()).render()

    assert ServerLoad.grid == 5, ServerLoad.grid
    for index in range(6):
        ax = ServerLoad.axes_drawn[index]
        plotted = np.asarray(ax.lines[0].get_ydata(), dtype=float)
        missing = np.flatnonzero(np.isnan(plotted))
        # sixty silent minutes are twelve whole buckets, and no bucket beside them is lost
        assert missing.size == 12, (index, missing.size)
        assert np.array_equal(missing, np.arange(missing[0], missing[-1] + 1)), (index, missing)
        bands = [patch for patch in ax.patches if isinstance(patch, Rectangle)]
        assert len(bands) == 1, f"panel {index} bands {len(bands)} runs"
        start = mdates.date2num(START + timedelta(minutes=595))
        end = mdates.date2num(START + timedelta(minutes=660))
        assert bands[0].get_x() == pytest.approx(start), index
        assert bands[0].get_width() == pytest.approx(end - start), index


@pytest.mark.asyncio
async def test_the_day_render_saves_a_png_for_the_eye(server_load, tmp_path):
    """The 24 h render at the new grid, saved whole so the panel can be looked at."""
    ServerLoad, answers = server_load
    answers['rows'] = long_samples(1440)
    report_env = env()
    await graph_for(report_env).render()
    data = report_env.buffer.getvalue()
    assert data[:8] == b'\x89PNG\r\n\x1a\n'
    width, height = struct.unpack('>II', data[16:24])
    assert width > 1000 and height > 1000, (width, height)
    assert corner_pixel(data) == ImageColor.getrgb(DARK['fig'])
    saved = tmp_path / 'serverload-day.png'
    saved.write_bytes(data)
    print(f"serverload-day.png {width}x{height} px {len(data)} bytes {saved}")
    report_env.buffer.close()

