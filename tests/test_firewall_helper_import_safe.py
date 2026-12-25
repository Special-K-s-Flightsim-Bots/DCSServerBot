"""
Importing firewall_helper must be inert.

The services walk imports every module under services/ on every bot boot, even
when the firewall plugin is not loaded. firewall_helper is an elevated helper
script: its log file and its COM probe belong to the helper process, not to
whoever imports it. A fresh import therefore calls neither os.makedirs nor
logging.FileHandler and attaches no handler; the log file and COM init happen
only on the main() path, and main() keeps the existing messages.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest

from services.firewall import firewall_helper as fw_helper

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / 'services' / 'firewall' / 'firewall_helper.py'
LOGGER_NAME = 'firewall_helper'


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

class _RecordHandler(logging.Handler):
    """Collect the logger's records without requiring propagation."""

    def __init__(self, records: list):
        super().__init__()
        self.records = records

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def isolated_logger():
    """Restore the firewall_helper logger's handler list after the test."""
    logger = logging.getLogger(LOGGER_NAME)
    before = list(logger.handlers)
    yield logger
    for handler in list(logger.handlers):
        if handler not in before:
            logger.removeHandler(handler)
            handler.close()


class _NoStartThread:
    """A thread that never runs its target."""

    def __init__(self, *args, **kwargs):
        self.started = False

    def start(self):
        self.started = True

    def join(self, timeout=None):
        pass


class _StoppedEvent:
    """An event that is already set, so main()'s wait loop returns at once."""

    def __init__(self):
        self._set = True

    def is_set(self):
        return self._set

    def set(self):
        self._set = True


def run_main(monkeypatch, tmp_path, records: list, events: list | None = None) -> list:
    """Run firewall_helper.main() with the pipe thread and the wait loop stubbed out.

    Returns the handlers main() attached to the firewall_helper logger. A
    'Thread.start' entry lands in `events` when the pipe thread is started.
    """
    events = events if events is not None else []

    class _Thread(_NoStartThread):
        def start(self):
            super().start()
            events.append('Thread.start')

    monkeypatch.setattr(fw_helper, '_log_dir', str(tmp_path))
    monkeypatch.setattr(fw_helper, '_COM_AVAILABLE', False)
    monkeypatch.setattr(fw_helper.threading, 'Thread', _Thread)
    monkeypatch.setattr(fw_helper.threading, 'Event', _StoppedEvent)
    monkeypatch.setattr(sys, 'argv', ['firewall_helper.py'])

    logger = logging.getLogger(LOGGER_NAME)
    before = list(logger.handlers)
    capture = _RecordHandler(records)
    logger.addHandler(capture)
    try:
        fw_helper.main()
    finally:
        logger.removeHandler(capture)
    # pytest's logging plugin attaches its own FileHandler(/dev/null) during a test.
    return [handler for handler in logger.handlers
            if handler not in before and isinstance(handler, logging.FileHandler)
            and handler.baseFilename != os.devnull]


# ---------------------------------------------------------------------------
# 1. A fresh import has no observable side effects
# ---------------------------------------------------------------------------

_IMPORT_PROBE = textwrap.dedent('''
    import importlib.util
    import logging
    import os
    import sys

    helper_path = sys.argv[1]

    class ForbiddenImportTimeCall(Exception):
        pass

    def _makedirs(*args, **kwargs):
        raise ForbiddenImportTimeCall("os.makedirs called while importing firewall_helper")

    def _file_handler(*args, **kwargs):
        raise ForbiddenImportTimeCall("logging.FileHandler called while importing firewall_helper")

    os.makedirs = _makedirs
    logging.FileHandler = _file_handler

    spec = importlib.util.spec_from_file_location('firewall_helper_import_probe', helper_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module._COM_AVAILABLE is False, module._COM_AVAILABLE
    assert module._logger.name == 'firewall_helper'
    assert module._logger.level == logging.DEBUG
    assert module._logger.propagate is False
    handlers = logging.getLogger('firewall_helper').handlers
    assert handlers == [], handlers
    print('IMPORT_SAFE')
''')


def test_a_fresh_import_calls_no_makedirs_no_file_handler_and_attaches_no_handler():
    """Import with os.makedirs and logging.FileHandler raising succeeds and stays handler-free."""
    result = subprocess.run(
        [sys.executable, '-c', _IMPORT_PROBE, str(HELPER_PATH)],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding='utf-8',
    )
    assert result.returncode == 0, result.stderr
    assert 'IMPORT_SAFE' in result.stdout, result.stdout


def test_importing_does_not_attach_a_handler_to_the_helper_logger():
    """The in-process import (done at collection) left the firewall_helper logger handler-free."""
    logger = logging.getLogger(LOGGER_NAME)
    # pytest's logging plugin attaches its own FileHandler(/dev/null) during a test.
    own = [handler for handler in logger.handlers
           if isinstance(handler, logging.FileHandler) and handler.baseFilename != os.devnull]
    assert own == []


# ---------------------------------------------------------------------------
# 2. The main() path owns the log file and the COM probe
# ---------------------------------------------------------------------------

def test_main_with_comtypes_attaches_the_file_handler_for_the_temp_log_dir(
        monkeypatch, tmp_path, isolated_logger):
    events = []
    comtypes = types.ModuleType('comtypes')
    comtypes_client = types.ModuleType('comtypes.client')
    comtypes.CLSCTX_ALL = 1
    comtypes.CoInitialize = lambda: events.append('CoInitialize')
    comtypes_client.CreateObject = lambda *args, **kwargs: None
    comtypes.client = comtypes_client
    monkeypatch.setitem(sys.modules, 'comtypes', comtypes)
    monkeypatch.setitem(sys.modules, 'comtypes.client', comtypes_client)

    records = []
    added = run_main(monkeypatch, tmp_path, records, events)

    assert fw_helper._COM_AVAILABLE is True
    assert events == ['CoInitialize', 'Thread.start']
    log_path = tmp_path / 'firewall_helper.log'
    assert [Path(handler.baseFilename) for handler in added] == [log_path]
    assert log_path.exists()
    text = log_path.read_text(encoding='utf-8')
    assert 'Importing comtypes...' in text, text
    assert 'comtypes imported and COM initialized' in text, text
    assert 'Firewall Helper started' in text, text


def test_main_without_comtypes_leaves_com_unavailable_and_logs_the_error(
        monkeypatch, tmp_path, isolated_logger):
    monkeypatch.setitem(sys.modules, 'comtypes', None)
    monkeypatch.setitem(sys.modules, 'comtypes.client', None)

    records = []
    run_main(monkeypatch, tmp_path, records)

    assert fw_helper._COM_AVAILABLE is False
    errors = [record.getMessage() for record in records if record.levelno == logging.ERROR]
    assert any(message.startswith('comtypes not installed:') for message in errors), errors
    assert (tmp_path / 'firewall_helper.log').exists()


def test_main_logs_com_initialisation_failure_and_leaves_com_unavailable(
        monkeypatch, tmp_path, isolated_logger):
    """The Windows thread-mode OSError lands in the log file and leaves _COM_AVAILABLE False."""
    comtypes = types.ModuleType('comtypes')
    comtypes_client = types.ModuleType('comtypes.client')
    comtypes.CLSCTX_ALL = 1

    def _coinitialize():
        raise OSError(-2147417850, 'Cannot change thread mode after it is set')

    comtypes.CoInitialize = _coinitialize
    comtypes_client.CreateObject = lambda *args, **kwargs: None
    comtypes.client = comtypes_client
    monkeypatch.setitem(sys.modules, 'comtypes', comtypes)
    monkeypatch.setitem(sys.modules, 'comtypes.client', comtypes_client)

    records = []
    run_main(monkeypatch, tmp_path, records)

    assert fw_helper._COM_AVAILABLE is False
    errors = [record.getMessage() for record in records if record.levelno == logging.ERROR]
    assert any(message.startswith('COM initialization failed:') for message in errors), errors
    text = (tmp_path / 'firewall_helper.log').read_text(encoding='utf-8')
    assert 'COM initialization failed:' in text, text


# ---------------------------------------------------------------------------
# 3. Command surface unchanged without a live comtypes
# ---------------------------------------------------------------------------

def test_rule_exists_command_keeps_its_answers_with_com_marked_available(monkeypatch):
    monkeypatch.setattr(fw_helper, '_COM_AVAILABLE', True)
    monkeypatch.setattr(fw_helper, 'rule_exists', lambda name: name == 'DCS-deny-tcp-10308')

    assert fw_helper.handle_command('rule_exists DCS-deny-tcp-10308') == 'OK'
    assert fw_helper.handle_command('rule_exists DCS-deny-udp-10308') == 'ERROR Rule does not exist'

    monkeypatch.setattr(fw_helper, '_COM_AVAILABLE', False)
    answer = fw_helper.handle_command('rule_exists DCS-deny-tcp-10308')
    assert answer.startswith('ERROR') and 'comtypes' in answer, answer
