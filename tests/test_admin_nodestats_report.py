"""``/node statistics``: five honest panels, a broken line over a gap, no twin axes.

WHAT THIS SUITE PINS
--------------------
* the figure carries five axes, one per measured series, and every axis plots exactly one line — a
  twin axis would add a sixth axes (and a second line), so the count is the whole assertion;
* a minute the node did not write is a NaN inside the plotted y-data, so the line breaks over the
  gap instead of being drawn straight across it — and the NaN sits between the neighbouring
  samples, never at either end;
* the panel titles say what is drawn: no panel claims a ``pool_size`` series (the table has no such
  column) and the asyncio panel names live tasks rather than a queue;
* with no rows at all, every one of the five axes carries the "No data available." text;
* the shipped figure renders to a real PNG, whose pixel size, byte count and render time are
  reported by ``test_the_figure_renders_and_its_size_is_reported``.

The ``nodestats`` read is faked; the report definition, the element and matplotlib are the real ones.
"""
from __future__ import annotations

import json
import logging
import struct
import time
import types
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import discord

from core.report import elements
from core.report.env import ReportEnv

#: The report this suite renders, relative to the repository root.
REPORT = Path('plugins/admin/reports/nodestats.json')

#: The configured pool size the first panel is pinned to.
POOL_MAX_SIZE = 35

LOGGER_NAME = 'report-test'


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


def env() -> ReportEnv:
    report_env = ReportEnv(bot(Pool()))
    report_env.report = 'nodestats.json'
    report_env.embed = discord.Embed(title='Node Statistics (hour)')
    report_env.params = {'node': 'Node-1', 'period': 'hour'}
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


# ═══════════════════════════════════════════════════ 1. five panels, one series each


@pytest.mark.asyncio
async def test_the_figure_has_five_panels_with_one_line_each(node_stats):
    """A twin axis is a SECOND axes on the same figure, so five axes is five single-series panels."""
    NodeStats, answers = node_stats
    answers['rows'] = gapped_rows()
    await graph_for(env()).render()

    figure_axes = NodeStats.figure_axes
    assert len(figure_axes) == 5, f"the figure carries {len(figure_axes)} axes"
    for index, ax in enumerate(figure_axes):
        assert len(ax.lines) == 1, f"panel {index} plots {len(ax.lines)} lines on one axis"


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

    titles = [ax.get_title() for ax in NodeStats.figure_axes]
    assert 'available connections' in titles[0].lower(), titles
    assert 'pool size' not in ' '.join(titles).lower(), titles
    assert 'pool_size' not in ' '.join(titles).lower(), titles
    assert 'tasks' in titles[4].lower(), titles
    assert 'queue' not in titles[4].lower(), titles
    assert 'DCS queue' in titles[3], titles
    for index, title in enumerate(titles):
        assert title, f"panel {index} has no title"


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
        texts = [text.get_text() for text in ax.texts]
        assert 'No data available.' in texts, f"panel {index} carries {texts}"


# ═══════════════════════════════════════════════════ 5. the shipped figure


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
