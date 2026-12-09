"""Reports: one figure at a time, off the loop's default executor, timed and bounded.

WHAT THIS SUITE PINS
--------------------
* two reports never plot together: the second waits for the first, and both figures are saved on the
  ``report_plot`` worker rather than on the loop's default executor;
* the default executor stays free while a figure is being saved, so ``asyncio.to_thread`` (and the
  DNS aiohttp resolves on it) still answers;
* a report that outlives ``REPORT_TIMEOUT`` answers ``ReportTimeout`` with a sentence naming the
  seconds, and the work behind it is left to finish instead of being cancelled inside matplotlib;
* every rendered report logs one line naming the data/query, plot and total milliseconds;
* nothing on the report path calls ``asyncio.to_thread``.

The stub bot carries what ``ReportElement`` reads (log, pools, node) and nothing else; the figures are
real matplotlib figures, saved to a real PNG.
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import re
import threading
import time
import types

from typing import Any

import discord
import pytest

from core.report import base, elements
from core.report.env import ReportEnv

LOGGER_NAME = 'report-test'


def _bot(logger) -> Any:
    """The member of ``DCSServerBot`` a report element touches."""
    return types.SimpleNamespace(
        log=logger, pool=None, apool=None, node=types.SimpleNamespace(name='Node-1'),
        version='1', sub_version='0')


def _env(report: str) -> ReportEnv:
    env = ReportEnv(_bot(logging.getLogger(LOGGER_NAME)))
    env.report = report
    env.embed = discord.Embed(title=report)
    return env


class _SpyGraph(elements.Graph):
    """A ``Graph`` whose plot records when it entered and left the render worker."""

    def __init__(self, *args, trace: list, hold: float = 0.0, block: threading.Event | None = None,
                 **kwargs):
        super().__init__(*args, **kwargs)
        self.trace = trace
        self.hold = hold
        self.block = block
        self.started = threading.Event()

    def _plot(self):
        self.trace.append(f"enter {self.env.report} {threading.current_thread().name}")
        self.started.set()
        try:
            if self.block is not None:
                self.block.wait(10)
            else:
                time.sleep(self.hold)
            super()._plot()
        finally:
            self.trace.append(f"exit {self.env.report} {threading.current_thread().name}")


def _graph(env: ReportEnv, trace: list, **kwargs) -> _SpyGraph:
    return _SpyGraph(env, width=2, height=2, cols=1, rows=1, elements=[], trace=trace, **kwargs)


def _report(monkeypatch, report_def: dict, filename: str = 'timed.json') -> base.Report:
    """A ``Report`` over an in-memory definition, with no file on disk."""
    monkeypatch.setattr(base.Report, 'load_report_def',
                        lambda self, plugin, name: (filename, report_def))
    return base.Report(_bot(logging.getLogger(LOGGER_NAME)), 'admin', filename)


# ------------------------------------------------------------------ serialised, off the default pool

@pytest.mark.asyncio
async def test_two_reports_plot_one_after_the_other():
    trace: list[str] = []
    graphs = [_graph(_env(f'report-{idx}.json'), trace, hold=0.2) for idx in (1, 2)]
    await asyncio.gather(*(graph.render() for graph in graphs))
    assert [entry.split()[0] for entry in trace] == ['enter', 'exit', 'enter', 'exit'], trace
    entered = [entry.split()[1] for entry in trace if entry.startswith('enter')]
    assert len(set(entered)) == 2, "the same report plotted twice"
    names = [entry.split()[2] for entry in trace]
    assert all(name.startswith('report_plot') for name in names), names


@pytest.mark.asyncio
async def test_the_plot_runs_on_the_report_worker_and_not_the_default_executor():
    seen: list[str] = []

    class _Recorder(elements.Graph):
        def _plot(self):
            seen.append(threading.current_thread().name)
            super()._plot()

    graph = _Recorder(_env('worker.json'), width=2, height=2, cols=1, rows=1, elements=[])
    await graph.render()
    assert seen and all(name.startswith('report_plot') for name in seen), seen


@pytest.mark.asyncio
async def test_asyncio_to_thread_answers_while_a_plot_is_running():
    release = threading.Event()
    graph = _graph(_env('blocked.json'), [], block=release)
    plot = asyncio.create_task(graph.render())
    while not graph.started.is_set():
        await asyncio.sleep(0.005)
    assert not plot.done(), "the plot finished before it could be observed blocking"
    answer = await asyncio.wait_for(asyncio.to_thread(lambda: 'answer'), 5)
    assert answer == 'answer', "the default executor was busy while a figure was saving"
    assert not plot.done()
    release.set()
    await asyncio.wait_for(plot, 10)


def test_the_report_path_never_uses_the_loop_default_executor():
    for module_name in ('core.report.elements', 'core.report.__utils'):
        source = inspect.getsource(importlib.import_module(module_name))
        assert 'asyncio.to_thread' not in source, f"{module_name} still submits to the default executor"


@pytest.mark.asyncio
async def test_a_sync_data_helper_runs_on_the_report_data_worker(monkeypatch):
    """A ``call`` input is a plain function: it is a report's data phase, not the loop's pool."""
    report = _report(monkeypatch, {}, filename='data.json')
    args = await base.parse_input(report, {}, [{'name': 'worker', 'call': 'threading.current_thread'}])
    worker = args['worker']
    assert worker.name.startswith('report_data'), worker.name


# ------------------------------------------------------------------------------ timed and bounded

@pytest.mark.asyncio
async def test_a_report_past_the_bound_answers_a_truthful_failure(monkeypatch):
    class _Slow(elements.EmbedElement):
        started = threading.Event()
        finished = threading.Event()

        async def render(self, **kwargs):
            type(self).started.set()
            await asyncio.sleep(0.5)
            type(self).finished.set()

    _Slow.started.clear()
    _Slow.finished.clear()
    monkeypatch.setattr(elements, '_Slow', _Slow, raising=False)
    monkeypatch.setattr(base, 'REPORT_TIMEOUT', 0.05)
    report = _report(monkeypatch, {'elements': [{'type': '_Slow'}]}, filename='slow.json')

    with pytest.raises(base.ReportTimeout, match=r'did not finish within 0\.05s'):
        await report.render()
    assert _Slow.started.is_set(), "the element never ran, so nothing was bounded"
    await asyncio.sleep(0.7)
    assert _Slow.finished.is_set(), "the work behind the bound was cancelled instead of left to finish"


@pytest.mark.asyncio
async def test_the_timing_line_names_data_plot_and_total(monkeypatch, caplog):
    report_def = {'elements': [{'type': 'Graph',
                               'params': {'width': 2, 'height': 2, 'cols': 1, 'rows': 1,
                                          'elements': []}}]}
    report = _report(monkeypatch, report_def)
    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        env = await report.render()

    assert env.filename, "the figure was not rendered"
    lines = [record.getMessage() for record in caplog.records if record.name == LOGGER_NAME]
    line = next(message for message in lines if message.startswith('timed.json:'))
    phases = re.findall(r'(data/query|plot|total) (\d+) ms', line)
    assert [phase for phase, _ in phases] == ['data/query', 'plot', 'total'], line
    assert int(dict(phases)['plot']) > 0, f"the plot phase measured nothing: {line}"
    # the timing line is instrumentation for a slow report: DEBUG only, never INFO
    levels = [record.levelno for record in caplog.records
              if record.name == LOGGER_NAME and 'data/query' in record.getMessage()]
    assert levels and all(level == logging.DEBUG for level in levels), \
        f"the timing line must sit at DEBUG only: {[logging.getLevelName(l) for l in levels]}"
    env.buffer.close()
