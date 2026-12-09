"""The task census: naming the coroutines behind an abnormal live-task count.

``nodestats.asyncio_queue`` stores the live task count but nothing names those tasks, so a
leak showed up only as a number climbing ~790 a minute. These pins cover the census line:
silent below the floor, one WARNING above it carrying the top groups, rate limited, and one
INFO line when the count recovers.
"""

import logging
from types import SimpleNamespace

import pytest

from services.monitoring.service import (
    MonitoringService,
    TASK_CENSUS_EVERY,
    TASK_CENSUS_FLOOR,
    TASK_CENSUS_TOP,
    TASK_CENSUS_UNKNOWN,
    coroutine_counts,
)

LOGGER = "monitoring-census-test"


def _monitor() -> MonitoringService:
    """The shipped census with nothing but the logger it needs."""
    service = object.__new__(MonitoringService)
    service.log = logging.getLogger(LOGGER)
    return service


def _task(qualname: str | None):
    """A stand-in for an asyncio.Task whose coroutine carries (or lacks) __qualname__."""
    coro = SimpleNamespace(**{'__qualname__': qualname}) if qualname else SimpleNamespace()
    return SimpleNamespace(get_coro=lambda: coro)


def _tasks(qualname: str | None, count: int) -> list:
    return [_task(qualname) for _ in range(count)]


def _records(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == LOGGER]


def test_below_the_floor_nothing_is_logged(caplog):
    """Three live tasks against a five-hundred floor: no census line at any level."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)

    line = _monitor().task_census(tasks=_tasks('bot.on_udp_packet', 3), now=1000.0)

    assert line is None
    assert _records(caplog) == []


def test_above_the_floor_names_the_groups_in_one_warning(caplog):
    """The leak case: thousands of tasks, the line carries total, delta and the top groups."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    tasks = _tasks('bot.on_udp_packet', 6100) + _tasks('screenshot.capture', 1200) + _tasks(None, 4)
    assert len(tasks) == 7304
    counts = coroutine_counts(tasks)
    assert counts['bot.on_udp_packet'] == 6100
    assert counts['screenshot.capture'] == 1200
    assert counts[TASK_CENSUS_UNKNOWN] == 4

    line = _monitor().task_census(tasks=tasks, now=1000.0)

    warnings = [record for record in _records(caplog) if record.levelno == logging.WARNING]
    assert len(warnings) == 1, "above the floor the census logs exactly one line"
    assert line is not None and line == warnings[0].getMessage()
    assert f"{len(tasks)} live tasks" in line
    assert '(+7304 since last, high 7304)' in line
    assert line.index('bot.on_udp_packet=6100') < line.index('screenshot.capture=1200')
    assert f"{TASK_CENSUS_UNKNOWN}=4" in line


def test_the_line_names_at_most_the_top_groups(caplog):
    """TASK_CENSUS_TOP bounds the line: a long tail of single tasks does not extend it."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    tasks = _tasks('bot.on_udp_packet', TASK_CENSUS_FLOOR)
    tasks += [_task(f'tail.{index}') for index in range(TASK_CENSUS_TOP + 5)]

    line = _monitor().task_census(tasks=tasks, now=1000.0)

    assert line is not None
    assert line.count('=') == TASK_CENSUS_TOP, "one '=' per named group, and no more groups"


def test_the_rate_limit_allows_one_line_per_window(caplog):
    """Two ticks inside TASK_CENSUS_EVERY with no growth: one line."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    tasks = _tasks('bot.on_udp_packet', TASK_CENSUS_FLOOR)
    service = _monitor()

    first = service.task_census(tasks=tasks, now=1000.0)
    second = service.task_census(tasks=tasks, now=1000.0 + TASK_CENSUS_EVERY / 2)

    assert first is not None
    assert second is None
    assert len([r for r in _records(caplog) if r.levelno == logging.WARNING]) == 1


def test_a_new_high_water_mark_logs_inside_the_window(caplog):
    """Growth outranks the rate limit: the second tick inside the window still logs."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    service = _monitor()

    first = service.task_census(tasks=_tasks('bot.on_udp_packet', TASK_CENSUS_FLOOR), now=1000.0)
    second = service.task_census(tasks=_tasks('bot.on_udp_packet', TASK_CENSUS_FLOOR + 100),
                                 now=1000.0 + TASK_CENSUS_EVERY / 2)

    warnings = [r for r in _records(caplog) if r.levelno == logging.WARNING]
    assert first is not None and second is not None
    assert len(warnings) == 2
    assert f"high {TASK_CENSUS_FLOOR + 100}" in second
    assert '(+100 since last' in second


def test_the_window_reopens_after_task_census_every(caplog):
    """A steady count is reported again once a full window has passed."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    tasks = _tasks('bot.on_udp_packet', TASK_CENSUS_FLOOR)
    service = _monitor()

    assert service.task_census(tasks=tasks, now=1000.0) is not None
    assert service.task_census(tasks=tasks, now=1000.0 + TASK_CENSUS_EVERY) is not None
    assert len([r for r in _records(caplog) if r.levelno == logging.WARNING]) == 2


def test_recovery_logs_one_info_line_and_goes_quiet(caplog):
    """Dropping under the floor says so once, then stops logging at any level."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    service = _monitor()
    assert service.task_census(tasks=_tasks('bot.on_udp_packet', TASK_CENSUS_FLOOR),
                               now=1000.0) is not None
    caplog.clear()

    first = service.task_census(tasks=_tasks('bot.on_udp_packet', 3), now=2000.0)
    second = service.task_census(tasks=_tasks('bot.on_udp_packet', 3), now=4000.0)

    records = _records(caplog)
    assert first is not None and second is None
    assert len(records) == 1, "recovery is announced once, not on every tick under the floor"
    assert records[0].levelno == logging.INFO
    assert "back to 3 live tasks" in records[0].getMessage()


def test_a_coroutine_without_qualname_counts_as_unknown():
    """A coroutine object missing __qualname__ is counted, not allowed to raise."""
    counts = coroutine_counts([_task('bot.on_udp_packet'), _task(None), _task(None)])

    assert counts == {'bot.on_udp_packet': 1, TASK_CENSUS_UNKNOWN: 2}


def test_a_real_task_is_skipped_when_it_is_the_current_one():
    """The loop's own task is excluded, so it cannot inflate its own census."""
    import asyncio

    async def _main():
        service = _monitor()
        myself = asyncio.current_task()
        other = asyncio.get_running_loop().create_task(asyncio.sleep(10))
        try:
            return service.task_census(tasks=[myself, other], now=1000.0), myself, other
        finally:
            other.cancel()

    line, myself, other = asyncio.run(_main())

    assert line is None, "one task left after excluding the current one is far below the floor"
