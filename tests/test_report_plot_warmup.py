"""Reports: the plot path is warm before the first report pays it.

WHAT THIS SUITE PINS
--------------------
* ``warm_plot_path`` renders a figure, closes it, and returns a positive millisecond duration;
* it returns instead of raising when matplotlib fails, and logs the failure;
* the ready handler schedules the warm-up exactly once, in the background, and never awaits it on
  the start-up path;
* the warm-up cost is reported at DEBUG, once per process start;
* a real figure rendered after the warm-up is a figure of its own: it saves its own PNG and leaves
  no figure behind.

The warm-up is the real one, against real matplotlib; only the failing-save case is patched.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import types

from typing import Any

import matplotlib
import discord
import pytest

from matplotlib.figure import Figure
from matplotlib import pyplot as plt

from core.report import base, elements
from services.bot import dcsserverbot

LOGGER_NAME = 'report-warm-up-test'


def _bot(logger) -> Any:
    """The member of ``DCSServerBot`` a report element touches."""
    return types.SimpleNamespace(
        log=logger, pool=None, apool=None, node=types.SimpleNamespace(name='Node-1'),
        version='1', sub_version='0')


class _WarmBot:
    """What the warm-up path of ``DCSServerBot`` touches: the log and the one task it keeps."""

    log = logging.getLogger(LOGGER_NAME)
    _plot_warm_up: asyncio.Task | None = None
    _warm_plot_path = dcsserverbot.DCSServerBot._warm_plot_path
    schedule_plot_warm_up = dcsserverbot.DCSServerBot.schedule_plot_warm_up


# ------------------------------------------------------------------------------- the warm-up itself

def test_the_warm_up_renders_closes_and_times_a_figure():
    before = plt.get_fignums()
    milliseconds = elements.warm_plot_path()
    assert isinstance(milliseconds, float), type(milliseconds)
    assert milliseconds > 0, f"the warm-up measured nothing: {milliseconds}"
    assert plt.get_fignums() == before, "the warm-up left its figure behind"


def test_the_warm_up_returns_when_matplotlib_raises(monkeypatch, caplog):
    def _boom(*args, **kwargs):
        raise RuntimeError('no renderer today')

    monkeypatch.setattr(Figure, 'savefig', _boom)
    before = plt.get_fignums()
    with caplog.at_level(logging.WARNING, logger=elements.__name__):
        milliseconds = elements.warm_plot_path()
    assert isinstance(milliseconds, float)
    assert any('warm-up' in record.getMessage().lower() for record in caplog.records), \
        "a failed warm-up was swallowed without a word"
    assert plt.get_fignums() == before, "a failed warm-up left its figure behind"


def test_the_warm_up_names_the_matplotlib_cache_directory():
    cache = elements.matplotlib_cache_dir()
    assert isinstance(cache, str) and cache, cache
    assert cache == matplotlib.get_cachedir(), cache


# --------------------------------------------------------------------------- scheduled, and not awaited

@pytest.mark.asyncio
async def test_the_ready_handler_schedules_the_warm_up_once_and_does_not_await_it(caplog):
    bot = _WarmBot()
    bot.log = logging.getLogger(LOGGER_NAME)
    with caplog.at_level(logging.DEBUG, logger=elements.__name__):
        task = bot.schedule_plot_warm_up()
        assert isinstance(task, asyncio.Task), "the warm-up was not scheduled in the background"
        assert not task.done(), "the warm-up ran before the ready handler returned"
        assert bot.schedule_plot_warm_up() is None, "the warm-up was scheduled a second time"
        await asyncio.wait_for(task, 60)
    assert bot._plot_warm_up is task


@pytest.mark.asyncio
async def test_the_ready_handler_logs_one_debug_line_with_milliseconds_and_cache(caplog):
    bot = _WarmBot()
    bot.log = logging.getLogger(LOGGER_NAME)
    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        await bot._warm_plot_path()
    records = [record for record in caplog.records if record.name == LOGGER_NAME]
    line = next(record for record in records if 'Plot path warm' in record.getMessage())
    assert line.levelno == logging.DEBUG, \
        f"the warm-up cost is not reported at DEBUG: {logging.getLevelName(line.levelno)}"
    message = line.getMessage()
    assert 'ms' in message, message
    assert elements.matplotlib_cache_dir() in message, message


@pytest.mark.asyncio
async def test_the_warm_up_cost_is_logged_at_debug_once_per_start(caplog):
    bot = _WarmBot()
    bot.log = logging.getLogger(LOGGER_NAME)
    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        first = bot.schedule_plot_warm_up()
        assert first is not None, "the first start did not schedule the warm-up"
        second = bot.schedule_plot_warm_up()
        assert second is None, "a second start scheduled a second warm-up"
        await asyncio.wait_for(first, 60)
    lines = [record.getMessage() for record in caplog.records
             if record.name == LOGGER_NAME and 'Plot path warm' in record.getMessage()]
    assert len(lines) == 1, f"the warm-up cost was reported {len(lines)} times per start"


@pytest.mark.asyncio
async def test_the_warm_up_runs_on_the_report_plot_worker(monkeypatch):
    seen: list[str] = []

    def _record() -> float:
        seen.append(threading.current_thread().name)
        return 1.0

    monkeypatch.setattr(dcsserverbot, 'warm_plot_path', _record)
    await _WarmBot._warm_plot_path(_WarmBot())  # type: ignore[arg-type]
    assert seen and all(name.startswith('report_plot') for name in seen), seen


def test_on_ready_calls_the_scheduler_once_and_never_awaits_it():
    source = inspect.getsource(dcsserverbot.DCSServerBot.on_ready)
    assert source.count('schedule_plot_warm_up()') == 1, \
        "the ready handler does not schedule the warm-up exactly once"
    assert 'await self.schedule_plot_warm_up' not in source, \
        "the warm-up is awaited on the start-up path"
    assert 'await self._warm_plot_path' not in source, \
        "the warm-up is awaited on the start-up path"


# ------------------------------------------------------------- a real render after the warm-up is whole

@pytest.mark.asyncio
async def test_a_real_render_after_the_warm_up_stands_on_its_own():
    elements.warm_plot_path()
    env = base.ReportEnv(_bot(logging.getLogger(LOGGER_NAME)))
    env.report = 'after-warm.json'
    env.embed = discord.Embed(title='after-warm')
    before = plt.get_fignums()
    graph = elements.Graph(env, width=2, height=2, cols=1, rows=1, elements=[])
    await graph.render()
    assert env.filename and env.filename.endswith('.png'), env.filename
    assert env.buffer is not None and env.buffer.getvalue()[:8] == b'\x89PNG\r\n\x1a\n', \
        "the real render did not produce its own PNG"
    assert plt.get_fignums() == before, "the real render left its figure behind"
    env.buffer.close()
