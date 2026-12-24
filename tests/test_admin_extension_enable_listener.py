"""The ``enableExtension`` event path on a running server installs before prepare/startup.

``AdminEventListener.enable`` must leave an installable extension installed on its server before
``prepare()``/``startup()`` run, even when the config has no ``autoupdate`` key. The fake server
double mirrors ``ServerImpl``: ``config_extension`` records the write, ``init_extensions`` loads a
not-yet-loaded extension, and ``run_on_extension`` invokes the extension's own method.
"""
from __future__ import annotations

import asyncio
import inspect
import types

import pytest

from core import Status
from core.extension import InstallableExtension
from plugins.admin.listener import AdminEventListener

EXTENSION = "Fake"


class FakeExtension(InstallableExtension):
    """An installable extension that records its lifecycle calls and tracks installed/running."""

    def __init__(self, server, config, *, installed: bool):
        self.server = server
        self.config = config
        self.calls: list[str] = []
        self.installed = installed
        self.running = False

    async def install(self, version: str | None = None) -> bool:
        self.calls.append("install")
        self.installed = True
        return True

    async def prepare(self) -> bool:
        self.calls.append("prepare")
        return True

    async def startup(self, *, quiet: bool = False) -> bool:
        self.calls.append("startup")
        self.running = True
        return True

    def is_installed(self) -> bool:
        return self.installed

    def is_running(self) -> bool:
        return self.running


class FakeServer:
    """The slice of ``ServerImpl`` the listener calls, over one fake extension."""

    def __init__(self, *, installed: bool):
        self.name = "TEST-1"
        self.status = Status.RUNNING
        self.installed = installed
        self.extensions: dict[str, FakeExtension] = {}
        self.config = {"enabled": True}
        self.writes: list[tuple] = []
        self.initialised = 0

    def build(self) -> FakeExtension:
        return FakeExtension(self, self.config, installed=self.installed)

    async def config_extension(self, name: str, config: dict | None = None) -> dict:
        self.writes.append((name, config))
        if config:
            self.config = self.config | config.get("Instance", {})
        return self.config

    async def init_extensions(self) -> list[str]:
        self.initialised += 1
        if EXTENSION not in self.extensions:
            self.extensions[EXTENSION] = self.build()
        return list(self.extensions)

    async def run_on_extension(self, extension: str, method: str, **kwargs):
        ext = self.extensions.get(extension)
        if not ext:
            if method == "is_installed":
                ext = self.build()
                self.extensions[extension] = ext
            else:
                raise ValueError(f"Extension {extension} not found.")
        if not hasattr(ext, method):
            raise ValueError(f"Command {method} not found in extension {extension}.")
        result = getattr(ext, method)(**kwargs)
        if inspect.iscoroutine(result):
            return await result
        return result


def listener() -> AdminEventListener:
    plugin = types.SimpleNamespace(
        bot=types.SimpleNamespace(bus=None),
        node=types.SimpleNamespace(config={}),
        pool=None,
        apool=None,
        locals={},
        loop=asyncio.get_running_loop(),
    )
    return AdminEventListener(plugin)


CONFIG = {"Instance": {"enabled": True}}


@pytest.mark.asyncio
async def test_enable_installs_before_prepare_and_startup():
    """An uninstalled, autoupdate-less installable extension is installed first."""
    server = FakeServer(installed=False)

    assert await listener().enable(server, EXTENSION, CONFIG) is True

    ext = server.extensions[EXTENSION]
    assert "autoupdate" not in ext.config
    assert ext.calls == ["install", "prepare", "startup"], \
        "install() must run before prepare()/startup()"
    assert ext.is_installed() is True


@pytest.mark.asyncio
async def test_second_enable_with_loaded_running_extension_does_not_reinstall():
    """A second enable of an already loaded and running extension is a no-op."""
    server = FakeServer(installed=False)
    listener_ = listener()
    await listener_.enable(server, EXTENSION, CONFIG)
    ext = server.extensions[EXTENSION]

    assert await listener_.enable(server, EXTENSION, CONFIG) is True

    assert ext.calls == ["install", "prepare", "startup"], \
        "the loaded extension must not be installed again"


@pytest.mark.asyncio
async def test_already_installed_extension_only_prepares_and_starts():
    """CONTROL: an installed extension skips install() and still prepares/starts."""
    server = FakeServer(installed=True)

    assert await listener().enable(server, EXTENSION, CONFIG) is True

    ext = server.extensions[EXTENSION]
    assert ext.calls == ["prepare", "startup"]
    assert ext.is_installed() is True
