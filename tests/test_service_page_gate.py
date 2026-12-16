"""Pins for the page gate: a service that only exists for a website page stands down without it.

The radar and the replay index are only useful to a visitor, so an install whose site does not
link their page should not read telemetry, scan directories or bake tiles. The gate reads the
site block; a node that has none keeps its configured behaviour, which matters on a cluster node
that carries only its own configuration.
"""

from __future__ import annotations

import asyncio
import logging

from pathlib import Path
from types import SimpleNamespace

import pytest

from services.radar.service import RadarService
from services.tacview.service import TacviewService


class StubNode:
    """What ``Service.__init__`` touches, plus the fields the gate reads."""

    def __init__(self, config_dir):
        self.name = "node-1"
        self.config_dir = str(config_dir)
        self.config = {"validation": "none"}
        self.pool = None
        self.apool = None
        self.instances: dict = {}
        self.locals: dict = {}
        self.master = True
        self.is_remote = False


def _site(tmp_path, nav: str, enabled: bool = True):
    body = f"sites:\n  root:\n    slug: ''\n    nav: [{nav}]\n"
    if not enabled:
        body += "    enabled: false\n"
    (tmp_path / "site.yaml").write_text(body, encoding="utf-8")


@pytest.mark.asyncio
async def test_the_radar_stands_down_when_the_site_does_not_offer_its_page(tmp_path):
    _site(tmp_path, "overview, leaderboard")
    subject = RadarService(StubNode(tmp_path))
    subject.locals = {"DEFAULT": {"enabled": True}}
    subject._in_registry_cascade = True

    await subject.start()

    assert subject._idle is True
    assert subject.schedule.is_running() is False
    assert subject._bake_task is None


@pytest.mark.asyncio
async def test_the_radar_runs_when_a_site_offers_the_page_and_does_not_bake_when_told_not_to(tmp_path):
    _site(tmp_path, "overview, radar")
    subject = RadarService(StubNode(tmp_path))
    subject.locals = {"DEFAULT": {"enabled": False, "auto_bake": False}}
    subject._in_registry_cascade = True

    await subject.start()
    try:
        assert subject._idle is False
        assert subject.schedule.is_running() is True
        assert subject._bake_task is None, "auto_bake: false still spawned a bake"
    finally:
        await subject.stop()


@pytest.mark.asyncio
async def test_a_disabled_site_does_not_keep_the_radar_alive(tmp_path):
    _site(tmp_path, "overview, radar", enabled=False)
    subject = RadarService(StubNode(tmp_path))
    subject.locals = {"DEFAULT": {"enabled": True}}
    subject._in_registry_cascade = True
    await subject.start()
    assert subject._idle is True


@pytest.mark.asyncio
async def test_the_replay_index_stands_down_without_the_replays_page(tmp_path):
    _site(tmp_path, "overview, radar")
    subject = TacviewService(StubNode(tmp_path))
    subject.locals = {"DEFAULT": {"index": {"minutes": 5}}}
    subject._in_registry_cascade = True

    await subject.start()

    assert subject._idle is True
    assert subject.schedule.is_running() is False


@pytest.mark.asyncio
async def test_the_replay_index_runs_when_the_page_is_offered(tmp_path):
    _site(tmp_path, "overview, replays")
    subject = TacviewService(StubNode(tmp_path))
    subject.locals = {"DEFAULT": {"index": {"minutes": 5}}}
    subject._in_registry_cascade = True

    await subject.start()
    try:
        assert subject._idle is False
        assert subject.schedule.is_running() is True
    finally:
        await subject.stop()


@pytest.mark.asyncio
async def test_a_node_with_no_site_block_keeps_its_configured_behaviour(tmp_path):
    """A cluster node that carries no site.yaml must not silently switch the map off."""
    subject = RadarService(StubNode(tmp_path))
    subject.locals = {"DEFAULT": {"enabled": False, "auto_bake": False}}
    subject._in_registry_cascade = True
    await subject.start()
    try:
        assert subject._idle is False
        assert subject.schedule.is_running() is True
    finally:
        await subject.stop()


@pytest.mark.asyncio
async def test_the_radar_does_not_bake_with_no_config_file_at_all(tmp_path, monkeypatch, caplog):
    """With no site file the gate answers ``None``: the reader runs, no bake is spent on a guess.

    ``auto_bake`` defaults on, so the only thing holding the bake back is the unreadable site
    block. The start line names the file, so an operator reads why the tiles were skipped.
    """
    built: list = []

    class FakeRunner:
        def __init__(self, node, root, **kwargs):
            built.append(root)

        def jobs(self):
            return [SimpleNamespace(theatre="Kola")]

        async def ensure_all(self):
            return 1

    monkeypatch.setattr("services.radar.service.BakeRunner", FakeRunner)

    node = StubNode(tmp_path)
    subject = RadarService(node)
    subject.locals = {}
    subject._in_registry_cascade = True

    with caplog.at_level(logging.DEBUG, logger="services.radar.service"):
        await subject.start()
        try:
            assert subject._idle is False
            assert subject.schedule.is_running() is True
            assert subject._bake_task is None
            await asyncio.sleep(0.05)
            assert built == [], "a bake was started without a readable site block"
        finally:
            await subject.stop()

    assert "there is no site file at" in caplog.text
    assert str(Path(tmp_path).resolve() / "site.yaml") in caplog.text
