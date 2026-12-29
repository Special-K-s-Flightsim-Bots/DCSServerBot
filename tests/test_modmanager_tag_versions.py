"""Pins for release-tag case handling: a release tag ``V6.0.0`` and asset ``..._v6.0.0.zip``.

GitHub release tags may carry a leading ``v`` or ``V``, while a package asset name carries the
lowercase form. The pins drive the real ``ModManagerService`` methods against release JSON shaped
like the real one, and assert the normalised version, the selected asset, the written file name and
the installed-vs-latest verdicts, plus the read model's update chip.
"""
from __future__ import annotations

import pathlib

import pytest

try:
    from core.data.const import Status
    from services.modmanager import service as service_module
    from services.modmanager.service import Folder, ModManagerService
    from services.webservice.readmodels.mods import update_chip
except ImportError as ex:  # pragma: no cover - depends on the bot's deps being installed
    pytest.skip(f"the bot's core cannot be imported ({ex})", allow_module_level=True)

from test_modmanager_install_packages import (  # noqa: E402
    InstallSpy, _Node as InstallNode, _server, _service as _install_service,
)
from test_modmanager_node_aware import _Node, _service  # noqa: E402

REPO = "https://github.com/DCMii-viper/dcmii-f16-server"
PACKAGE = "DCMii_F16_Server_ROOT"
ASSET_6 = f"{PACKAGE}_v6.0.0.zip"
ASSET_524 = f"{PACKAGE}_v5.2.4.zip"
URL_6 = f"https://93.184.216.34/download/V6.0.0/{ASSET_6}"
URL_524 = f"https://93.184.216.34/download/V5.2.4/{ASSET_524}"


def _releases(prefix: str = "V") -> list[dict]:
    return [
        {
            "tag_name": f"{prefix}6.0.0",
            "assets": [
                {"name": "README.txt", "browser_download_url": "https://93.184.216.34/README.txt"},
                {"name": ASSET_6, "browser_download_url": URL_6},
            ],
        },
        {
            "tag_name": f"{prefix}5.2.4",
            "assets": [{"name": ASSET_524, "browser_download_url": URL_524}],
        },
    ]


class _Content:
    def __init__(self, body: bytes):
        self._body = body

    async def iter_chunked(self, size: int):
        yield self._body


class _Response:
    def __init__(self, *, data=None, body: bytes = b"PK\x03\x04placeholder", status: int = 200):
        self._data = data
        self._body = body
        self.status = status
        self.headers: dict = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def raise_for_status(self):
        return None

    async def json(self):
        return self._data

    @property
    def content(self):
        return _Content(self._body)


def _install_session(monkeypatch, releases: list[dict]) -> None:
    """Answer the GitHub release endpoints from *releases* and every other URL with a zip body."""

    class Session:
        opened = 0

        def __init__(self, *args, **kwargs):
            type(self).opened += 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url, **kwargs):
            if url.endswith("/releases/latest"):
                return _Response(data=releases[0])
            if url.endswith("/releases"):
                return _Response(data=releases)
            return _Response(body=b"PK\x03\x04placeholder")

    monkeypatch.setattr(service_module, "ClientSession", Session)


def _release_service(tmp_path: pathlib.Path) -> ModManagerService:
    root = tmp_path / "RootFolder"
    root.mkdir()
    service = _service(packages={"RootFolder": str(root), "SavedGames": str(tmp_path)})
    service.node.proxy = None
    service.node.proxy_auth = None
    return service


# --------------------------------------------------------------------------------- the helper


@pytest.mark.parametrize(("value", "expected"), [
    ("V6.0.0", "6.0.0"),
    ("v6.0.0", "6.0.0"),
    ("  V6.0.0  ", "6.0.0"),
    ("vv6.0.0", "v6.0.0"),
    ("6.0.0v", "6.0.0v"),
    ("6.0.0", "6.0.0"),
    ("", ""),
    (None, ""),
])
def test_the_tag_prefix_helper_strips_one_leading_v_and_whitespace_only(value, expected):
    assert service_module._strip_tag_prefix(value) == expected


# -------------------------------------------------------------------- release version reads


@pytest.mark.parametrize("prefix", ["V", "v"])
@pytest.mark.asyncio
async def test_repo_versions_and_latest_drop_the_tag_prefix(tmp_path, monkeypatch, prefix):
    _install_session(monkeypatch, _releases(prefix))
    service = _release_service(tmp_path)

    assert await service.get_latest_repo_version(REPO) == "6.0.0"
    assert await service._release_tags(REPO) == ["6.0.0", "5.2.4"]
    assert await service.get_repo_versions(REPO) == {"6.0.0", "5.2.4"}


@pytest.mark.parametrize("prefix", ["V", "v"])
@pytest.mark.asyncio
async def test_get_download_url_selects_the_asset_by_package_and_version(tmp_path, monkeypatch, prefix):
    _install_session(monkeypatch, _releases(prefix))
    service = _release_service(tmp_path)

    url = await service.get_download_url(REPO, PACKAGE, "6.0.0")

    assert url == URL_6, "the named asset is chosen even beside a second unrelated asset"


@pytest.mark.parametrize("version", ["6.0.0", "V6.0.0", "v6.0.0"])
@pytest.mark.asyncio
async def test_download_keeps_the_asset_file_name_and_never_builds_a_vv_name(tmp_path, monkeypatch, version):
    _install_session(monkeypatch, _releases("V"))
    service = _release_service(tmp_path)
    root = tmp_path / "RootFolder"

    await service.download(URL_6, Folder.RootFolder, version, force=True)

    assert sorted(p.name for p in root.iterdir()) == [ASSET_6]
    assert ModManagerService.parse_filename(ASSET_6) == (PACKAGE, "6.0.0")


# ------------------------------------------------------------------ install_packages verdicts


class _UninstallSpy:
    def __init__(self):
        self.calls: list[tuple] = []

    async def __call__(self, server, folder, package_name, version, force=False, repo=None):
        if isinstance(folder, str):
            folder = Folder(folder)
        self.calls.append((server.name, folder, package_name, version))
        return True


def _installed_service(tmp_path, installed: str):
    root, saved_games = tmp_path / "root", tmp_path / "sg"
    root.mkdir()
    saved_games.mkdir()
    node = InstallNode("node-1", remote=False)
    server = _server("DCMii-1", node, Status.SHUTDOWN)
    service = _install_service(
        root, saved_games, {"DCMii-1": server},
        packages=[{"name": PACKAGE, "source": "RootFolder", "version": "6.0.0"}],
    )

    async def fake_installed(reference, folder, package_name):
        return installed

    service.get_installed_package = fake_installed
    return service, server


@pytest.mark.asyncio
async def test_install_packages_treats_installed_V6_0_0_as_latest_6_0_0(tmp_path):
    service, _server_double = _installed_service(tmp_path, "V6.0.0")
    install, uninstall = InstallSpy(), _UninstallSpy()
    service.install_package, service.uninstall_package = install, uninstall

    await service.install_packages()

    assert install.calls == [] and uninstall.calls == []


@pytest.mark.asyncio
async def test_install_packages_updates_installed_V5_2_4_to_6_0_0(tmp_path):
    service, _server_double = _installed_service(tmp_path, "V5.2.4")
    install, uninstall = InstallSpy(), _UninstallSpy()
    service.install_package, service.uninstall_package = install, uninstall

    await service.install_packages()

    assert uninstall.calls == [("DCMii-1", Folder.RootFolder, PACKAGE, "V5.2.4")]
    assert install.calls == [("DCMii-1", Folder.RootFolder, PACKAGE, "6.0.0")]


# --------------------------------------------------------------------------------- the chip


def test_update_chip_ignores_the_tag_prefix_case():
    availability = {
        PACKAGE: {"versions": ["V6.0.0", "V5.2.4"], "latest": "V6.0.0",
                  "repo": "", "downloaded": True},
    }

    assert update_chip(availability, PACKAGE, "6.0.0") is None
    chip = update_chip(availability, PACKAGE, "5.2.4")
    assert chip is not None and chip["version"] == "V6.0.0"
