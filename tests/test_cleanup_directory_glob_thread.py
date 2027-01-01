import asyncio
import logging
import os
import threading
import time
import types
from pathlib import Path

import pytest

from services.cleanup.service import CleanupService

pytestmark = pytest.mark.asyncio


def _service() -> CleanupService:
    service = object.__new__(CleanupService)
    service.log = logging.getLogger("tests.cleanup")
    service.node = types.SimpleNamespace(name="test-node")
    return service


def _make_old_file(path: Path, age_days: int = 60) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("data", encoding="utf-8")
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))


def _make_fresh_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("data", encoding="utf-8")


async def _drive_ticker(release: threading.Event, ticks: int = 5) -> None:
    """Yield to the loop until the ticker has made progress, then release the gate."""
    for _ in range(ticks):
        await asyncio.sleep(0)
    release.set()


async def test_blocking_glob_does_not_stall_loop_and_cleanup_still_runs(tmp_path, monkeypatch):
    old_file = tmp_path / "old.log"
    _make_old_file(old_file)

    release = threading.Event()
    scan_threads: list[threading.Thread] = []
    original_glob = Path.glob

    def blocking_glob(self, pattern):
        scan_threads.append(threading.current_thread())
        if not release.wait(timeout=2):
            raise TimeoutError("event loop made no progress while the glob was blocked")
        yield from original_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", blocking_glob)

    ticker = asyncio.create_task(_drive_ticker(release))
    await _service().do_directory_cleanup(
        None, {"directory": str(tmp_path), "pattern": "*.log", "delete_after": 30}
    )
    await ticker

    assert release.is_set()
    assert scan_threads, "glob was never called"
    assert scan_threads[0] is not threading.main_thread()
    assert not old_file.exists()


async def test_glob_raising_after_one_path_still_runs_off_loop(tmp_path, monkeypatch):
    old_file = tmp_path / "old.log"
    _make_old_file(old_file)

    release = threading.Event()
    scan_threads: list[threading.Thread] = []
    original_glob = Path.glob

    def raising_glob(self, pattern):
        scan_threads.append(threading.current_thread())
        if not release.wait(timeout=2):
            raise TimeoutError("event loop made no progress while the glob was blocked")
        yield next(iter(original_glob(self, pattern)))
        raise OSError("boom after first path")

    monkeypatch.setattr(Path, "glob", raising_glob)

    ticker = asyncio.create_task(_drive_ticker(release))
    with pytest.raises(OSError, match="boom after first path"):
        await _service().do_directory_cleanup(
            None, {"directory": str(tmp_path), "pattern": "*.log", "delete_after": 30}
        )
    await ticker

    assert release.is_set()
    assert scan_threads and scan_threads[0] is not threading.main_thread()


async def test_directory_cleanup_keeps_pattern_recursive_and_age_behaviour(tmp_path):
    _make_old_file(tmp_path / "old_top.log")
    _make_old_file(tmp_path / "sub" / "old_nested.log")
    _make_fresh_file(tmp_path / "sub" / "fresh_nested.log")
    unrelated = tmp_path / "sub" / "keep.txt"
    _make_old_file(unrelated)

    service = _service()
    await service.do_directory_cleanup(
        None,
        {"directory": str(tmp_path), "pattern": "*.log", "recursive": True, "delete_after": 30},
    )

    assert not (tmp_path / "old_top.log").exists()
    assert not (tmp_path / "sub" / "old_nested.log").exists()
    assert (tmp_path / "sub" / "fresh_nested.log").exists()
    assert unrelated.exists()
