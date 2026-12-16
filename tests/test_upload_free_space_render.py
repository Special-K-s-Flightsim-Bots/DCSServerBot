"""The two surfaces that show the destination drive's free space, rendered through the real app.

* the Missions tab draws ONE line under the upload card's destination sentence — the drive chip, what
  is free, how big the drive is and the node that owns it — when ``list_missions`` measured it, and
  NOTHING when it could not;
* the music page's library card draws the same figure as one header tag beside the node tag.

Both are pinned in both directions: a page that always drew the line would pass a present-only pin
while promising a figure it never measured, and a page that never drew it would pass an absent-only
one while hiding the number the operator needs.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from core.services.registry import ServiceRegistry
from core.utils.os import drive_label
from services.webservice.pages import music as music_page
from test_webui_missions_tab import BASE_DIR, SERVER_A, MissionNode
from test_webui_missions_upload_busy import fleet
from test_webui_music import PLAYLIST, FakeMusic
from test_webui_write_pause import (  # noqa: F401 - fixtures imported on purpose
    build, clean_registry, client, config_dir, sign_in,
)
from test_webui_write_pause import fleet as music_fleet

GIB = 1024 ** 3
MIB = 1024 ** 2

NODE = "dcs-a-01"


def with_disk(monkeypatch, total, free):
    """Give every mission server's node the primitive, answering one figure."""

    async def disk_space(self, path):
        return total, free

    monkeypatch.setattr(MissionNode, "disk_space", disk_space, raising=False)


def without_disk(monkeypatch):
    """A node that cannot answer — the pre-primitive agent."""

    async def disk_space(self, path):
        raise RuntimeError("this node cannot answer")

    monkeypatch.setattr(MissionNode, "disk_space", disk_space, raising=False)


async def missions_tab(http):
    response = await http.get(f"/fleet/{SERVER_A}?tab=missions")
    assert response.status_code == 200, response.text[:300]
    return response.text


# ────────────────────────────────────────────────────────────── 1. the Missions tab

@pytest.mark.asyncio
async def test_the_upload_card_states_the_destination_drives_free_space(config_dir, clean_registry,
                                                                        monkeypatch):
    with_disk(monkeypatch, 500 * GIB, 120 * GIB)
    app = build(config_dir, fleet(), plugins=("mission",))
    async with client(app) as http:
        await sign_in(http, "specialk")
        html = await missions_tab(http)

    assert "120.0 GiB free of 500.0 GiB" in html, "the free and total figures are drawn"
    assert f"on node {NODE}" in html, "the sentence names the node that measured it"
    # the drive chip stands beside the figure, and a drive with room wears no warn chip. The label is
    # the node's own spelling of the drive, so it is derived the way the node derives it — a POSIX
    # mount point on Linux, `C:` on Windows.
    assert f'class="tag mono">{drive_label(BASE_DIR)}' in html
    assert 'class="tag a">120.0 GiB' not in html


@pytest.mark.asyncio
async def test_a_short_drive_is_drawn_with_the_warn_chip(config_dir, clean_registry, monkeypatch):
    """A drive that cannot take the largest upload the console accepts is marked, not hidden."""
    with_disk(monkeypatch, 500 * GIB, 40 * MIB)
    app = build(config_dir, fleet(), plugins=("mission",))
    async with client(app) as http:
        await sign_in(http, "specialk")
        html = await missions_tab(http)

    assert "40.0 MiB free of 500.0 GiB" in html
    assert 'class="tag a">40.0 MiB free of' in html, "the figure wears the warn chip"


@pytest.mark.asyncio
async def test_the_upload_card_draws_no_figure_when_the_node_cannot_measure(config_dir,
                                                                           clean_registry,
                                                                           monkeypatch):
    without_disk(monkeypatch)
    app = build(config_dir, fleet(), plugins=("mission",))
    async with client(app) as http:
        await sign_in(http, "specialk")
        html = await missions_tab(http)

    assert "free of" not in html, "no figure is invented for a drive that was not measured"
    assert 'data-disk-free' not in html, "the file control carries no room to compare against"


@pytest.mark.asyncio
async def test_the_file_control_carries_the_free_bytes_for_the_client_warning(config_dir,
                                                                             clean_registry,
                                                                             monkeypatch):
    with_disk(monkeypatch, 500 * GIB, 120 * GIB)
    app = build(config_dir, fleet(), plugins=("mission",))
    async with client(app) as http:
        await sign_in(http, "specialk")
        html = await missions_tab(http)

    assert f'data-disk-free="{120 * GIB}"' in html
    assert "data-file-warn=" in html


# ──────────────────────────────────────────────────────────────── 2. the music page

@pytest.fixture
def music_service():
    """Register the music double under the real service class for this test only."""
    from core.services.registry import ServiceRegistry
    from services.music.service import MusicService

    service = FakeMusic()
    saved = ServiceRegistry._singletons.get(MusicService)
    ServiceRegistry._singletons[MusicService] = service
    try:
        yield service
    finally:
        if saved is None:
            ServiceRegistry._singletons.pop(MusicService, None)
        else:
            ServiceRegistry._singletons[MusicService] = saved


@pytest.fixture
def library_disk(monkeypatch):
    """Answer the library read with a payload carrying *figure* (``None`` = no figure at all)."""

    def install(figure):
        real_read = music_page._read

        async def read(request, qualname, **params):
            result = await real_read(request, qualname, **params)
            if qualname == "read_music_library" and getattr(result, "success", False):
                data = dict(getattr(result, "data", None) or {})
                if figure is not None:
                    data["disk"] = dict(figure)
                result.data = data
            return result

        monkeypatch.setattr(music_page, "_read", read)

    return install


async def playlist_page(http):
    response = await http.get(music_page.playlist_url(PLAYLIST))
    assert response.status_code == 200, response.text[:300]
    return response.text


@pytest.mark.asyncio
async def test_the_library_card_shows_the_drive_beside_the_node(config_dir, music_service,
                                                                library_disk):
    library_disk({"drive": "D:", "free": 5 * GIB, "total": 9 * GIB})
    app = build(config_dir, music_fleet(), plugins=("music",))
    async with client(app) as http:
        await sign_in(http, "mod1")
        html = await playlist_page(http)

    assert "D: · 5.0 GiB free of 9.0 GiB" in html
    # the figure IS the tag's text; the tag carries no room attribute, because the music upload
    # (`static/music-upload.js`) never reads one — the header states the figure, and nothing else does
    assert 'data-disk-free' not in html, "the music library tag states its room, it does not carry it"
    assert 'class="tag a mono"' not in html, "a drive with room wears no warn chip"


@pytest.mark.asyncio
async def test_a_short_music_drive_wears_the_warn_chip(config_dir, music_service, library_disk):
    library_disk({"drive": "D:", "free": 10 * MIB, "total": 9 * GIB})
    app = build(config_dir, music_fleet(), plugins=("music",))
    async with client(app) as http:
        await sign_in(http, "mod1")
        html = await playlist_page(http)

    assert "10.0 MiB free of 9.0 GiB" in html
    assert 'class="tag a mono"' in html


@pytest.mark.asyncio
async def test_the_library_card_draws_no_tag_without_a_figure(config_dir, music_service,
                                                              library_disk):
    library_disk(None)
    app = build(config_dir, music_fleet(), plugins=("music",))
    async with client(app) as http:
        await sign_in(http, "mod1")
        html = await playlist_page(http)

    assert "free of" not in html
    assert 'data-disk-free' not in html


# ─────────────────────────────────────────────── 3. the library payload carries the figure

def test_the_library_read_passes_the_services_disk_figure_through(monkeypatch):
    """The service measures the drive; the ACTION must carry it, or the header tag can never draw."""
    import asyncio

    from test_music_actions import NODE, RecordingService, context

    from core.actions import discover_actions, read_action
    from services.music import MusicService

    discover_actions(["music"])
    monkeypatch.setitem(ServiceRegistry._singletons, MusicService,
                        RecordingService(read_library={
                            "node": NODE, "folders": [], "files": 0, "seconds": 0.0,
                            "scanned": 1.0,
                            "disk": {"drive": "D:", "free": 5 * GIB, "total": 9 * GIB}}))
    result = asyncio.run(read_action("read_music_library", context()))

    assert result.success is True
    assert getattr(result, "disk") == {"drive": "D:", "free": 5 * GIB, "total": 9 * GIB}
    assert result.data["disk"]["free"] == 5 * GIB, "the figure must reach the payload the page reads"


def test_a_service_that_measured_nothing_leaves_the_figure_absent(monkeypatch):
    import asyncio

    from test_music_actions import NODE, RecordingService, context

    from core.actions import discover_actions, read_action
    from services.music import MusicService

    discover_actions(["music"])
    monkeypatch.setitem(ServiceRegistry._singletons, MusicService,
                        RecordingService(read_library={
                            "node": NODE, "folders": [], "files": 0, "seconds": 0.0,
                            "scanned": 1.0}))
    result = asyncio.run(read_action("read_music_library", context()))

    assert result.success is True
    assert getattr(result, "disk") is None


# ─────────────────────────────────── 4. the browser-side warning, driven by the shipped script

FILEPICK_JS = Path(__file__).parent.parent / "services" / "webservice" / "static" / "filepick.js"
FILEPICK_HARNESS = Path(__file__).parent / "filepick_harness.js"

requires_node_js = pytest.mark.skipif(shutil.which("node") is None,
                                      reason="node is not installed: the shipped script cannot be run")


@pytest.fixture(scope="module")
def filepick() -> dict:
    """The shipped filepick.js driven through the harness: the name readout AND the space warning."""
    done = subprocess.run(["node", str(FILEPICK_HARNESS), str(FILEPICK_JS)],
                          capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@requires_node_js
def test_a_file_larger_than_the_free_space_gets_the_warning_beside_its_name(filepick):
    assert filepick["tooBig"] == "Huge.miz — " + "Not enough room on D:"
    assert filepick["tooBigWarn"] is True, "the warn class must ride with the sentence"


@requires_node_js
def test_a_file_that_fits_gets_no_warning(filepick):
    """The negative control: without it the pin proves only that the script can render text."""
    assert filepick["fits"] == "Small.miz"
    assert filepick["fitsWarn"] is False


@requires_node_js
def test_a_control_without_the_figures_keeps_the_plain_readout(filepick):
    assert filepick["noFigure"] == "Whatever.miz"
