"""The web service must not take Ctrl+C away from the bot.

``uvicorn.Server.serve()`` wraps its run in ``capture_signals()``, which on the main thread replaces
the process's SIGINT/SIGTERM handlers with uvicorn's ``handle_exit``. The service runs that ``serve()``
as a task on the bot's own event loop, so the Python default handler that raises ``KeyboardInterrupt``
was gone for as long as the web server served, and uvicorn's handler then waited out a live update
stream before re-raising anything. The bot now serves through ``SignalFreeServer``, whose
``capture_signals()`` registers nothing, so the interrupt reaches ``asyncio_run`` again.

Every pin below fails on the old wiring: the subclass pin (zero ``signal.signal`` calls), the
construction pin (both the ``__init__`` server and the one ``stop()`` leaves behind), and the
``asyncio_run`` pin that guards the interrupt against a later ``except BaseException``.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import types

from pathlib import Path

import pytest
import uvicorn

from services.webservice.service import SignalFreeServer, WebService


@pytest.fixture(autouse=True)
def _bot_argv(monkeypatch):
    """The config validator's ``unique_port`` reads ``COMMAND_LINE_ARGS.node``.

    A test process is not one of the bot's own entry points, so the parser's ``-n/--node`` attribute
    never exists. pykwalify loads ``core/utils/validators.py`` as a fresh extension module, so only
    the patch on ``core.commandline`` reaches it.
    """
    import core.commandline as commandline
    monkeypatch.setattr(commandline, "COMMAND_LINE_ARGS",
                        types.SimpleNamespace(node="master", config="config"))


def _config_dir(tmp_path: Path) -> Path:
    """A config directory that already carries a service config, so ``__init__`` builds a server."""
    (tmp_path / "services").mkdir(exist_ok=True)
    (tmp_path / "services" / "webservice.yaml").write_text(
        "DEFAULT:\n  listen: 127.0.0.1\n  port: 9877\n", encoding="utf-8")
    return tmp_path


def _node(config_dir: Path) -> types.SimpleNamespace:
    return types.SimpleNamespace(config_dir=str(config_dir), pool=None, apool=None,
                                 config={"validation": "strict"}, name="master")


# --------------------------------------------------- the class serves without touching the handlers

def test_capture_signals_registers_no_process_handler(monkeypatch):
    """``SignalFreeServer.capture_signals()`` calls ``signal.signal`` zero times.

    The uvicorn base class is measured under the same spy first: without that half the pin would
    pass on a spy that never sees anything, which is the failure mode this test exists to prevent.
    """
    calls: list[int] = []

    def spy(sig, handler):
        calls.append(sig)
        return None

    monkeypatch.setattr(signal, "signal", spy)

    # the spy is live: uvicorn's own implementation registers every signal it handles (SIGINT and
    # SIGTERM everywhere; SIGBREAK too on Windows), and restores them
    from uvicorn.server import HANDLED_SIGNALS
    stock = uvicorn.Server(config=uvicorn.Config(app=lambda scope, receive, send: None))
    with stock.capture_signals():
        pass
    assert calls == list(HANDLED_SIGNALS) * 2, \
        "the spy must see uvicorn registering its handlers, or it proves nothing"

    calls.clear()
    free = SignalFreeServer(config=uvicorn.Config(app=lambda scope, receive, send: None))
    before = signal.getsignal(signal.SIGINT)
    with free.capture_signals():
        during = signal.getsignal(signal.SIGINT)
    after = signal.getsignal(signal.SIGINT)

    assert calls == [], "the signal-free server must register no handler at all"
    assert during is before, "SIGINT keeps the bot's own handler while the server runs"
    assert after is before, "and nothing is restored on the way out, because nothing was replaced"


def test_the_class_does_not_inherit_uvicorns_capture():
    """A pin on the override itself: the class replaces uvicorn's ``capture_signals``."""
    assert SignalFreeServer.capture_signals is not uvicorn.Server.capture_signals


# ------------------------------------------------------------- the service builds that class

def test_the_service_builds_the_signal_free_server(tmp_path):
    """The ``__init__`` server — the one a first start serves — is the signal-free class."""
    service = WebService(_node(_config_dir(tmp_path)))
    assert isinstance(service.server, SignalFreeServer)
    assert type(service.server) is SignalFreeServer


@pytest.mark.asyncio
async def test_the_restart_path_leaves_a_signal_free_server_behind(monkeypatch):
    """``stop()`` replaces the server it drained with the signal-free class, not the stock one.

    ``stop()`` is where a master/agent switch rebuilds the server; a stock ``uvicorn.Server`` left
    there would hand the handlers back to uvicorn at the next start.
    """
    from services.webservice import db_pool

    async def fake_close() -> None:
        """The pool is not under test here."""

    monkeypatch.setattr(db_pool, "close", fake_close)

    service = object.__new__(WebService)
    service.node = types.SimpleNamespace(unregister_callback=lambda *a, **k: None)
    service.name = "WebService"
    service.log = logging.getLogger("test.webservice.signal")
    service.running = False
    service._in_registry_cascade = True      # no registry cascade: this pin is the class it rebuilds
    service.ui = None
    service.upgrade_task = service.dcs_task = service.warm_task = service.scope_task = None
    service.dcs_tasks = set()
    service.config = types.SimpleNamespace(app=None)
    service.app = object()
    service.server = uvicorn.Server(config=uvicorn.Config(app=lambda scope, receive, send: None))

    async def serve(sockets=None) -> None:
        """A uvicorn server that returns at once: this pin is the class it is rebuilt as."""

    service.server.serve = serve
    service.task = asyncio.get_running_loop().create_task(serve())

    await WebService.stop(service)

    assert isinstance(service.server, SignalFreeServer), \
        f"stop() must rebuild a signal-free server, found {type(service.server)!r}"
    assert service.task is None


# --------------------------------------------------------- the interrupt still escapes asyncio_run

def test_asyncio_run_lets_a_keyboard_interrupt_escape():
    """``asyncio_run`` propagates ``KeyboardInterrupt`` — a blanket ``except`` may never eat it."""
    from core.utils import helper

    async def interrupt() -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        helper.asyncio_run(interrupt())
