"""Pins for the UPS monitoring tick: one bad NUT reply must not end the loop.

The tick is ``UPSService.monitoring``'s body. It is driven directly through the loop object's
``coro`` attribute, never by starting the one-minute timer, so no test here waits on real time or
needs a live node.

A ``Service`` cannot be constructed without one, so the instance is built with
``object.__new__(UPSService)`` and given exactly the four attributes the body reads: ``log``,
``on_battery``, ``bus`` and ``get_config``. The NUT client is stubbed at
``services.ups.service.PyNUTClient`` — the name the module itself calls — so the production branch
selection in the body stays exercisable.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.ups import service as ups_service  # noqa: E402  (path set above)
from services.ups.nut2 import PyNUTError  # noqa: E402

#: The reply a healthy UPS sends; every control case starts from a copy of it.
OL_REPLY = {"ups.status": "OL", "battery.charge": "100", "device.model": "Test UPS"}
OB_REPLY = {"ups.status": "OB", "battery.charge": "50", "device.model": "Test UPS"}

POWER_FAILURE = ("*** Attention ***\n"
                 "Server PC has a power failure. Expect a shutdown at any minute!")
POWER_BACK = "Power is back, happy flying!"


class CapturingHandler(logging.Handler):
    """Collects every record the service logger emits."""

    def __init__(self):
        super().__init__(level=logging.NOTSET)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)

    def errors(self) -> list[logging.LogRecord]:
        return [record for record in self.records if record.levelno >= logging.ERROR]


class RecordingServer:
    """A non-remote server double whose popups are recorded instead of sent."""

    is_remote = False

    def __init__(self, name: str, popups: list):
        self.name = name
        self._popups = popups

    async def sendPopupMessage(self, coalition, message):
        self._popups.append(message)


class BusStub:
    """The service bus as the tick reads it: a ``servers`` mapping of server doubles."""

    def __init__(self, *servers):
        self.servers = {server.name: server for server in servers}


class ClientStub:
    """Stand-in for ``PyNUTClient``: returns ``reply`` or raises ``error`` on ``list_vars``."""

    def __init__(self, reply=None, error=None, calls=None, **kwargs):
        self.reply = reply
        self.error = error
        self.calls = calls if calls is not None else []
        self.kwargs = kwargs

    def list_vars(self, device):
        self.calls.append((device, self.kwargs))
        if self.error is not None:
            raise self.error
        return dict(self.reply)


@pytest.fixture
def log_handler():
    handler = CapturingHandler()
    logger = logging.getLogger("tests.ups.service")
    logger.handlers = [handler]
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    return handler


@pytest.fixture
def popups():
    return []


@pytest.fixture
def service(log_handler, popups):
    """A UPS service with the four attributes the tick body reads, and nothing else."""
    instance = object.__new__(ups_service.UPSService)
    instance.log = logging.getLogger("tests.ups.service")
    instance.on_battery = False
    instance.bus = BusStub(RecordingServer("node-1", popups))
    instance.get_config = lambda: {"host": "x", "port": 3493, "device": "ups",
                                  "thresholds": {}}
    return instance


def drive(service):
    """Run one tick of the loop body and let the popup tasks it scheduled run to completion.

    The body schedules popups with ``asyncio.create_task``, so a tick that returns is not a tick
    whose popups have run: the loop is pumped until those tasks finish.
    """
    async def tick():
        await ups_service.UPSService.monitoring.coro(service)
        for _ in range(5):
            await asyncio.sleep(0)

    asyncio.run(tick())


def stub_client(reply=None, error=None, calls=None):
    """Patch the NUT client in the service module's own namespace."""
    return mock.patch.object(ups_service, "PyNUTClient",
                            lambda **kwargs: ClientStub(reply=reply, error=error, calls=calls,
                                                        **kwargs))


# Case 1: the card's fix — an exception that is not a PyNUTError must not escape the tick.

def test_a_value_error_does_not_escape_the_tick(service, log_handler, popups):
    with stub_client(error=ValueError("boom")):
        drive(service)

    errors = log_handler.errors()
    assert len(errors) == 1, [record.getMessage() for record in log_handler.records]
    assert "ValueError: boom" in errors[0].getMessage()
    assert errors[0].exc_info is not None, "the failure is logged with its traceback"
    assert service.on_battery is False
    assert popups == []


def test_a_value_error_leaves_the_loop_body_callable(service):
    with stub_client(error=ValueError("first")):
        drive(service)
    with stub_client(reply=OL_REPLY):
        drive(service)          # the second tick runs; the first one's exception ended nothing

    assert service.on_battery is False


# Case 2: PyNUTError keeps its message shape.

def test_pynut_error_keeps_its_message(service, log_handler):
    with stub_client(error=PyNUTError("boom")):
        drive(service)

    errors = log_handler.errors()
    assert len(errors) == 1, [record.getMessage() for record in log_handler.records]
    assert errors[0].getMessage() == "Error connecting to UPS on x:3493: boom"


# Case 3: a reply without ups.status is skipped, not raised.

def test_a_reply_without_ups_status_is_skipped(service, log_handler, popups):
    with stub_client(reply={"battery.charge": "100"}):
        drive(service)

    errors = log_handler.errors()
    assert len(errors) == 1, [record.getMessage() for record in log_handler.records]
    assert "ups.status" in errors[0].getMessage()
    assert service.on_battery is False
    assert popups == []


def test_a_reply_without_ups_status_does_not_reset_on_battery(service, log_handler, popups):
    service.on_battery = True
    with stub_client(reply={"battery.charge": "100"}):
        drive(service)

    assert service.on_battery is True
    assert popups == []


# Cases 4-6: the unchanged path.

def test_a_battery_reply_raises_on_battery_and_warns_the_players(service, popups):
    with stub_client(reply=OB_REPLY):
        drive(service)

    assert service.on_battery is True
    assert popups, "the power-failure popup is sent"
    assert set(popups) == {POWER_FAILURE}


def test_a_mains_reply_after_a_battery_tick_reports_the_power_is_back(service, popups):
    with stub_client(reply=OB_REPLY):
        drive(service)
    popups.clear()

    with stub_client(reply=OL_REPLY):
        drive(service)

    assert service.on_battery is False
    assert popups == [POWER_BACK]


def test_a_mains_reply_while_already_on_mains_sends_nothing(service, popups):
    with stub_client(reply=OL_REPLY):
        drive(service)

    assert service.on_battery is False
    assert popups == []


# Cases 7-9: the handling half of the tick is guarded too — a bad server entry or a bad
# server object must not end the tick.

class ServerWithoutPopup:
    """A non-remote server double with no ``sendPopupMessage`` at all."""

    is_remote = False
    name = "no-popup"


class RawBusStub:
    """A bus whose ``servers`` mapping is given verbatim, so a ``None`` entry can be placed."""

    def __init__(self, servers: dict):
        self.servers = servers


def test_a_server_without_sendpopupmessage_does_not_escape_the_tick(service, log_handler, popups):
    service.bus = RawBusStub({"bad": ServerWithoutPopup()})

    with stub_client(reply=OB_REPLY):
        drive(service)          # must return, not raise

    errors = log_handler.errors()
    assert len(errors) == 1, [record.getMessage() for record in log_handler.records]
    assert "sendPopupMessage" in errors[0].getMessage()
    assert errors[0].exc_info is not None, "the failure is logged with its traceback"
    assert service.on_battery is True, "the tick reached the battery transition before failing"
    assert popups == []


def test_a_none_server_in_the_bus_does_not_escape_the_tick(service, log_handler, popups):
    service.bus = RawBusStub({"none": None})

    with stub_client(reply=OB_REPLY):
        drive(service)          # must return, not raise

    errors = log_handler.errors()
    assert len(errors) == 1, [record.getMessage() for record in log_handler.records]
    assert errors[0].exc_info is not None, "the failure is logged with its traceback"
    assert service.on_battery is True, "the tick reached the battery transition before failing"
    assert popups == []


def test_a_guarded_tick_leaves_the_next_tick_running(service):
    service.bus = RawBusStub({"none": None})
    with stub_client(reply=OB_REPLY):
        drive(service)

    service.bus = BusStub(RecordingServer("node-1", []))
    with stub_client(reply=OL_REPLY):
        drive(service)          # the next tick runs to completion

    assert service.on_battery is False


def test_cancellation_still_propagates_out_of_the_tick(service):
    with stub_client(error=asyncio.CancelledError()):
        with pytest.raises(asyncio.CancelledError):
            drive(service)


# Cases 10-16: ups.status is optional-but-possibly-empty, and a whitespace-separated list.

EMPTY_STATUS_REPLY = {"ups.status": "", "battery.charge": "100", "device.model": "Test UPS"}
OB_DISCHRG_REPLY = {"ups.status": "OB DISCHRG", "battery.charge": "50", "device.model": "Test UPS"}
OL_CHRG_REPLY = {"ups.status": "OL CHRG", "battery.charge": "50", "device.model": "Test UPS"}


def warnings_of(log_handler) -> list:
    """The WARNING-or-worse records that are not errors."""
    return [record for record in log_handler.records if record.levelno == logging.WARNING]


def test_an_absent_ups_status_key_logs_no_unknown_state_warning(service, log_handler, popups):
    """Control: the absent-key branch is the ERROR branch, not the empty-value one."""
    with stub_client(reply={"battery.charge": "100"}):
        drive(service)

    assert len(log_handler.errors()) == 1, [r.getMessage() for r in log_handler.records]
    assert warnings_of(log_handler) == [], [r.getMessage() for r in log_handler.records]
    assert service.on_battery is False
    assert popups == []


@pytest.mark.parametrize("on_battery", [False, True])
def test_an_empty_ups_status_warns_once_and_leaves_the_state_alone(service, log_handler, popups,
                                                                  on_battery):
    service.on_battery = on_battery

    with stub_client(reply=EMPTY_STATUS_REPLY):
        drive(service)

    assert log_handler.errors() == [], [r.getMessage() for r in log_handler.records]
    warnings = warnings_of(log_handler)
    assert len(warnings) == 1, [r.getMessage() for r in log_handler.records]
    message = warnings[0].getMessage()
    assert "unknown" in message
    assert "power-failure detection is inactive" in message
    assert service.on_battery is on_battery
    assert popups == []


def test_two_empty_status_ticks_log_the_warning_only_once(service, log_handler, popups):
    with stub_client(reply=EMPTY_STATUS_REPLY):
        drive(service)
    assert len(warnings_of(log_handler)) == 1

    with stub_client(reply=EMPTY_STATUS_REPLY):
        drive(service)          # the status stayed empty: nothing new is logged

    assert len(warnings_of(log_handler)) == 1, [r.getMessage() for r in log_handler.records]
    assert log_handler.errors() == []
    assert service.on_battery is False
    assert popups == []


def test_a_real_status_between_empty_ticks_rearms_the_warning(service, log_handler, popups):
    with stub_client(reply=EMPTY_STATUS_REPLY):
        drive(service)
    with stub_client(reply=OL_REPLY):
        drive(service)          # a non-empty status in between re-arms the warning
    assert len(warnings_of(log_handler)) == 1

    with stub_client(reply=EMPTY_STATUS_REPLY):
        drive(service)

    assert len(warnings_of(log_handler)) == 2, [r.getMessage() for r in log_handler.records]
    assert service.on_battery is False
    assert popups == []


def test_a_multi_token_battery_status_is_detected_and_warns_the_players(service, log_handler,
                                                                       popups):
    with stub_client(reply=OB_DISCHRG_REPLY):
        drive(service)

    assert service.on_battery is True
    assert log_handler.errors() == []
    assert popups, "the power-failure popup is sent"
    assert set(popups) == {POWER_FAILURE}


def test_a_multi_token_mains_status_reports_the_power_is_back(service, log_handler, popups):
    service.on_battery = True

    with stub_client(reply=OL_CHRG_REPLY):
        drive(service)

    assert service.on_battery is False
    assert log_handler.errors() == []
    assert popups == [POWER_BACK]


def test_a_single_token_battery_status_still_counts_as_on_battery(service, popups):
    """Control: splitting on whitespace did not break the single-symbol reply."""
    with stub_client(reply={"ups.status": "LB", "battery.charge": "50"}):
        drive(service)

    assert service.on_battery is True
    assert popups, "the power-failure popup is sent"
    assert set(popups) == {POWER_FAILURE}

