"""The `/foothold` console page: registration, scope offer/refusal, editor states and the Saves write."""
from __future__ import annotations

import asyncio
import hashlib
import io
import html
import json
import re
import threading
import types
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest

from core import Status
from conftest import asgi_client, contributors, permissions, stub_identity
from services.webservice import readmodels
from services.webservice.scope import Scope
from plugins.foothold import configdoc, missions
from plugins.foothold import webui as foothold_page
from plugins.foothold.missions import MissionInfo, TargetText, WriteResult
from test_webui_write_pause import build, config_dir, sign_in, token_of  # noqa: F401

SYNTHETIC = """\
-- Foothold release: v6.7.2
-- Foothold mission version: v6.7.2
-- Foothold map: Afghanistan

-- ============================================================================
-- Mission options
-- ============================================================================

-- Help prose for Era.
-- Second help line.
Era = "Modern"

-- Supported maps.
-- @gui label="PvP"
PvP = false

-- @gui label="Foothold locale" validValues="English (EN)=EN | German (DE)=DE"
FootholdLocale = "EN"

-- @gui label="Numeric bounded" min="1" max="10" step="0.5"
BoundedNumber = 5

-- @gui label="Locked Field" disabledWhen="Era:Modern"
LockedField = false

-- @gui label="Locked templates" editor="checkboxTable" disabledWhen="Era:Modern"
LockedTemplates = {
    ["One"] = false,
}

-- @gui label="Start From Incirlik" visibleWhen="StartNormal:true"
StartFromIncirlik = false
StartNormal = true

-- ============================================================================
-- PvP settings
-- ============================================================================

-- @gui label="Starting Territory Per Coalition" visibleWhen="PvP:true" validValues="30% Red / 30% Blue / 40% neutral=30 | 50% Red / 50% Blue / 0% neutral=50"
PvPStartingTerritoryPercent = 50

-- @gui label="Starting Funds" visibleWhen="PvP:true"
StartupFunds = {
    ["Blue"] = 1000,
    ["Red"] = 1000,
}

-- ============================================================================
-- Frequencies
-- ============================================================================

-- @gui label="Tanker radios" editor="fieldTable" fields="frequencyMHz:Frequency MHz:number|tacanChannel:TACAN (Y):number"
TankerRadioSettings = {
    ["Blue Arco"] = { frequencyMHz = 260, tacanChannel = 101 },
    ["Shell"] = { frequencyMHz = 253, tacanChannel = 103 },
}

-- ============================================================================
-- Ground Units
-- ============================================================================

-- @gui label="RED SAM templates" editor="checkboxTable"
RedTemplateEnabled = {
    ["SA-2"] = true, -- SA-2 [All]
    ["SA-3"] = false, -- SA-3 [All]
}

-- ============================================================================
-- F10 Map
-- ============================================================================

-- @gui label="Warehouse limits"
WarehouseLimits = {
    ["Ammo"] = 100,
    ["Fuel"] = 50,
}

ConnectionMapStyle = "default"

-- ============================================================================
-- AI Flights
-- ============================================================================

-- @gui label="AI flight cap"
AiFlightCap = {
    ["One"] = 1,
}
"""


_REPO = Path(foothold_page.__file__).resolve().parent.parent.parent
ICONS = _REPO / "services" / "webservice" / "templates" / "_icons.html"
NAV_GLYPHS_BLOCK = re.compile(r"\{% set NAV_GLYPHS = \{(.*?)\n\} %\}", re.S)


def _sprite_keys() -> set[str]:
    """The glyph names the shipped sprite declares: the keys of `NAV_GLYPHS` in `_icons.html`."""
    block = NAV_GLYPHS_BLOCK.search(ICONS.read_text(encoding="utf-8"))
    assert block, "_icons.html declares no NAV_GLYPHS table"
    return set(re.findall(r"^  '([a-z_]+)':", block.group(1), re.M))


def test_the_glyph_the_rail_entry_names_is_in_the_shipped_sprite():
    """The rail entry's drawing exists in `NAV_GLYPHS`: an unknown name renders an empty span."""
    keys = _sprite_keys()
    assert foothold_page.NAV_GLYPH in keys, (
        f"NAV_GLYPH {foothold_page.NAV_GLYPH!r} is not in NAV_GLYPHS: the rail entry would draw nothing")


class FakeNode:
    def __init__(self, name: str):
        self.name = name
        self.writes: list[tuple[str, str, bool]] = []

    async def read_file(self, path):
        raise FileNotFoundError(path)

    async def list_directory(self, path, *, pattern=None, traverse=False, ignore=None):
        return [], []

    async def list_files(self, path, *, pattern="*"):
        return []

    async def create_directory(self, path):
        return None

    async def remove_file(self, path):
        return None

    async def write_file(self, target, source, overwrite=False):
        self.writes.append((target, source, overwrite))
        return "OK"


class FakeServer:
    def __init__(self, name, managed_by=(), *, status=Status.RUNNING, node_name="dcs-01",
                 instance="DCS Main"):
        self.name = name
        self.display_name = name
        self.status = status
        self.node = FakeNode(node_name)
        self.instance = types.SimpleNamespace(name=instance, home=f"/{node_name}/{instance}")
        self.locals = {"managed_by": list(managed_by)} if managed_by else {}
        self.players = {}
        self.extensions = {}
        self.on_empty = {}
        self.restart_pending = False

    def is_populated(self):
        return self.status in (Status.RUNNING, Status.PAUSED) and bool(self.players)

    async def get_missions_dir(self):
        return f"/{self.node.name}/{self.instance.name}/Missions"


class FakeCluster:
    def __init__(self, servers):
        self.servers = list(servers)

    def source(self):
        return readmodels.LiveSource(servers=tuple(self.servers), instances=(), nodes={},
                                     node=None, log_path=None)


class Seam:
    def __init__(self):
        self.present = True
        self.text = SYNTHETIC
        self.missions_by_server: dict[str, list[MissionInfo]] = {}
        self.fail_servers: set[str] = set()
        self.targets: dict[str, str] = {}
        self.writes: list[tuple] = []
        self.defaults_text: str | None = None
        self.presets: dict[str, str] = {}
        self.preset_writes: list[tuple] = []
        self.uploads: list[tuple] = []
        self.installs: list[tuple] = []
        self.install_calls: list[tuple] = []
        self.recorded_uploads: list[tuple] = []

    async def list_foothold_missions(self, server):
        if server.name in self.fail_servers:
            raise RuntimeError("node unreachable")
        return list(self.missions_by_server.get(server.name, ()))

    @property
    def revision(self):
        if not self.present:
            return None
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    def _saves_path(self, server):
        return self.targets.get(
            server.name,
            f"/{server.node.name}/{server.instance.name}/Missions/Saves/Foothold Config.lua")

    async def read_target(self, server, mission):
        path = self._saves_path(server)
        return TargetText(path=path, text=self.text, present=self.present,
                          revision=self.revision)

    async def read_saves(self, server, mission):
        return await self.read_target(server, mission)

    async def read_mission_defaults(self, server, mission):
        text = self.text if self.defaults_text is None else self.defaults_text
        return ("l10n/DEFAULT/Foothold Config.lua", text,
                hashlib.sha256(text.encode("utf-8")).hexdigest())

    async def write_target(self, server, mission, text, *, create_only=False,
                           expected_revision=None, make_backup=False, pending=""):
        name = getattr(mission, "name", None) or "Config"
        self.writes.append((server.name, name, text))
        path = self._saves_path(server)
        if expected_revision is not None and expected_revision != self.revision:
            return WriteResult(ok=False, path=path, status="stale")
        self.text = text
        return WriteResult(ok=True, path=path, status="ok")

    async def list_presets(self, server, mission):
        return sorted(self.presets, key=str.casefold)

    async def read_preset(self, server, mission, name):
        path = self._saves_path(server).rsplit("/", 1)[0] + f"/Foothold Presets/Normal/{name}.lua"
        if name not in self.presets:
            return TargetText(path=path, text="", present=False)
        text = self.presets[name]
        return TargetText(path=path, text=text, present=True,
                          revision=hashlib.sha256(text.encode("utf-8")).hexdigest())

    async def save_preset(self, server, mission, name, target):
        path = self._saves_path(server).rsplit("/", 1)[0] + f"/Foothold Presets/Normal/{name}.lua"
        if name in self.presets:
            return WriteResult(ok=False, path=path, status="already_present",
                               error="A preset with that name already exists.")
        if len(self.presets) >= 3:
            return WriteResult(ok=False, path=path, status="limit",
                               error="This Config already has three presets.")
        self.presets[name] = target.text
        self.preset_writes.append((server.name, name, target.text))
        return WriteResult(ok=True, path=path, status="ok")

    async def remove_preset(self, server, preset):
        name = preset.path.rsplit("/", 1)[-1].removesuffix(".lua")
        self.presets.pop(name, None)

    def validate_text(self, text):
        return configdoc.check_syntax(text)

    async def review_upload(self, server, name, data):
        current = await self.read_target(server, None)
        directory = await server.get_missions_dir()
        revision = hashlib.sha256(name.encode("utf-8") + b"\0" + data).hexdigest()
        plan = missions.MissionDownload(
            name=name, data=data, directory=directory,
            entry="l10n/DEFAULT/Foothold Config.lua", defaults=self.text,
            current=current, era="Modern", exists=False, revision=revision)
        info = MissionInfo(name, "", "", "l10n/DEFAULT/Foothold Config.lua",
                           "v6.7.2", "v6.7.2", "Afghanistan", False, current.present)
        self.uploads.append((server.name, name, len(data)))
        return plan, info

    async def install_download(self, server, plan, *, update_config, filename=None, options=None, variants=None):
        name = missions.download_filename(plan.name if filename is None else filename)
        path = f"{plan.directory}/{name}"
        self.install_calls.append((server.name, name, update_config, options))
        self.installs.append((server.name, path))
        config = None
        if update_config:
            text = missions.proposed_config(plan)
            self.writes.append((server.name, "Foothold Config.lua", text))
            config = WriteResult(ok=True, path=plan.current.path, status="ok",
                                 created=not plan.current.present)
        return WriteResult(ok=True, path=path, status="ok"), config

    def record_upload(self, server, path, info):
        self.recorded_uploads.append((server.name, path, info.name))

    def install(self, monkeypatch):
        monkeypatch.setattr(foothold_page.missions, "list_foothold_missions",
                            self.list_foothold_missions)
        monkeypatch.setattr(foothold_page.missions, "read_target", self.read_target)
        monkeypatch.setattr(foothold_page.missions, "write_target", self.write_target)
        monkeypatch.setattr(foothold_page.missions, "validate_text", self.validate_text)
        monkeypatch.setattr(foothold_page.missions, "read_saves", self.read_saves)
        monkeypatch.setattr(foothold_page.missions, "read_mission_defaults",
                            self.read_mission_defaults)
        monkeypatch.setattr(foothold_page.missions, "list_presets", self.list_presets)
        monkeypatch.setattr(foothold_page.missions, "read_preset", self.read_preset)
        monkeypatch.setattr(foothold_page.missions, "save_preset", self.save_preset)
        monkeypatch.setattr(foothold_page.missions, "remove_preset", self.remove_preset)
        monkeypatch.setattr(foothold_page.missions, "review_upload", self.review_upload)
        monkeypatch.setattr(foothold_page.missions, "install_download", self.install_download)
        monkeypatch.setattr(foothold_page.missions, "record_upload", self.record_upload)
        return self


def _mission(name="Foothold Afghanistan v6.7.2.miz", *, release="v6.7.2", active=True,
             saves_present=True):
    return MissionInfo(
        name=name,
        path=f"/dcs-01/DCS Main/Missions/{name}",
        relative_path=name,
        config_entry="l10n/DEFAULT/Foothold Config.lua",
        release=release,
        mission_version=release,
        map="Afghanistan",
        active=active,
        saves_present=saves_present,
    )


def _cluster():
    a = FakeServer("Syria '82", ["Host A"], node_name="dcs-01", instance="DCS Main")
    b = FakeServer("Nevada Poker Night", ["Host B"], status=Status.STOPPED,
                   node_name="growler", instance="DCS Dedicated")
    return a, b


def _enable_load(server, monkeypatch):
    """Keep the real mission actions and Scheduler. Only the DCS boundary is a double."""
    from test_scheduler_no_reload import build as build_scheduler

    scheduler = build_scheduler(monkeypatch)
    monkeypatch.setattr(foothold_page, "_scheduler", lambda: scheduler)
    server.current_mission = types.SimpleNamespace(filename="old.miz", display_name="Old")
    rotation = ["old.miz"]

    async def add(path, *, autostart):
        rotation.append(path)
        return rotation

    server.addMission = AsyncMock(side_effect=add)
    server.getMissionList = AsyncMock(return_value=rotation)
    server.setStartIndex = AsyncMock()
    server.loadMission = AsyncMock(return_value=True)
    return scheduler


def _app(config_dir, cluster, *, users=None):
    saved = dict(contributors.contributors())
    contributors.set_contributors({foothold_page.OWNER: foothold_page.register_pages})
    try:
        return build(config_dir, FakeCluster(cluster), users=users)
    finally:
        contributors.set_contributors(saved)


@pytest.mark.asyncio
async def test_files_only_preview_and_install_use_the_original(config_dir, monkeypatch):
    from plugins.foothold import releases
    from test_foothold_workflows import _files_envelope_fixture

    original, envelope, payload, _, _ = _files_envelope_fixture()
    files = {"foothold-files.json": envelope, "Foothold-files-v2.0.0.zip": payload}
    assets = {name: releases.ReleaseAsset(name, f"{releases.RELEASE_URL}/download/v2.0.0/{name}",
                                          len(data), hashlib.sha256(data).hexdigest()) for name, data in files.items()}
    server, _ = _cluster()
    server.is_remote = True
    mission = _mission("Day.miz", release="v1.0.0")
    backup = "/dcs-01/DCS Main/Missions/.dcssb/Day.miz.orig"
    Seam().install(monkeypatch).missions_by_server[server.name] = [mission]

    async def latest():
        return releases.Release("v2.0.0", assets)

    async def download(asset, **kwargs):
        return files[asset.name]

    async def listing(directory, *, pattern):
        return [(backup, len(original), 1)] if pattern == ".dcssb/Day.miz.orig" else []

    async def read(path):
        assert path == backup
        return original

    monkeypatch.setattr(releases, "latest", latest)
    monkeypatch.setattr(releases, "download", download)
    server.node.list_files = listing
    server.node.read_file = read
    params = {"server": server.name, "mission": mission.name}
    async with asgi_client(_app(config_dir, [server])) as http:
        await sign_in(http, "hoster")
        page = await http.get(foothold_page.UPDATES_PATH, params=params)
        digest = hashlib.sha256(original).hexdigest()
        assert f'name="source_digest" value="{digest}"' in page.text
        reply = await http.post(foothold_page.UPDATES_PATH, data={
            **params, "_csrf_token": token_of(page.text), "update_action": "files",
            "release_tag": "v2.0.0", "source_digest": digest})
    assert reply.status_code == 303
    (target, _, overwrite), = server.node.writes
    assert target == "/dcs-01/DCS Main/Missions/Day - v2.0.0 (files).miz" and not overwrite


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["next_start", "custom", "aircraft", "declined", "loadout", "skip_loadout", "embedded", "unconfirmed", "multi", "stale", "write_failed", "markers_failed", "copy_failed",
                                  "unchanged", "load", "later", "mixed_load", "two_loads", "slow_load", "failed_load",
                                  "roster", "skip_roster", "skip_scripts", "custom_copy", "skip_custom", "warehouses"]
                         + [f"waypoint_conflict_{lang}" for lang in ("cn", "de", "es", "fr", "it", "pl", "pt", "ru", "tr")])
async def test_verified_copies_merge_config_before_rotation(config_dir, monkeypatch, case):
    from unittest.mock import AsyncMock
    from plugins.foothold import missionbatch as batch, releases
    from test_foothold_missionbatch import (BINDINGS, CONFIG, archive, delayed_script, entries, package,
                                            manual_fixture, roster_mission, table)

    old, new = entries("v1.0"), entries("v1.1", True)
    old["warehouses"] = b"warehouses={airports={},warehouses={}}"
    new["warehouses"] = b"warehouses={airports={{dynamicSpawn=true}},warehouses={}}"
    custom_copy = case in ("custom_copy", "skip_custom")
    if custom_copy:
        manual_fixture(old)
        manual_fixture(new)
    roster = case in ("roster", "skip_roster", "skip_scripts")
    if roster:
        for mission in (old, new):
            mission["mission"] = roster_mission(mission["mission"])
    defaults = new[batch.ROOT + CONFIG] + SYNTHETIC[SYNTHETIC.index("-- ==="):]
    new[batch.ROOT + CONFIG] = defaults
    if case == "custom":
        for mission in (old, new):
            trig = {field: {} for field in ("actions", "flag", "conditions", "func", "funcStartup")}
            mission["mission"] = mission["mission"][:-1] + b'["trig"]=' + table(trig).encode() + b',["trigrules"]={},}'
    if case in ("aircraft", "declined"):
        for mission in (old, new):
            mission["mission"] = mission["mission"].replace(b'["unitId"]=2,', b'["unitId"]=2,["AddPropAircraft"]={},')
    if case in ("loadout", "skip_loadout"):
        for mission in (old, new):
            mission["mission"] = mission["mission"].replace(
                b'["unitId"]=2,["skill"]="High"', b'["unitId"]=2,["skill"]="High",["payload"]={["fuel"]=10}')
    source, left = package("v1.0", old)
    target, right = package("v1.1", new)
    change = dict(planes=1, vehicles=1, zones=1, moose="ResKey_Action_1", scripts=BINDINGS)
    transition = dict(source=left, target=right, map="Syria Extended", change=change)
    files = {left["name"]: source, right["name"]: target,
             batch.MANIFEST: json.dumps(dict(schema=1, release="v1.1", transitions=[transition])).encode()}
    if case == "custom":
        files[batch.LAYOUT_MANIFEST] = json.dumps(dict(schema=2, release="v1.1", transitions=[transition])).encode()
        files[batch.MANIFEST] = b"must prefer the v2 catalog"
    assets = {n: releases.ReleaseAsset(n, f"{releases.RELEASE_URL}/download/v1.1/{n}", len(b),
                                       hashlib.sha256(b).hexdigest()) for n, b in files.items() if n != left["name"]}
    monkeypatch.setattr(releases, "latest", AsyncMock(return_value=releases.Release("v1.1", assets)))
    monkeypatch.setattr(releases, "download", AsyncMock(side_effect=lambda asset, **kw: files[asset.name]))
    two_servers = case in ("mixed_load", "two_loads")
    servers = _cluster()[:2 if case == "multi" or two_servers else 1]
    if roster:
        old["mission"] = roster_mission(entries("v1.0")["mission"], custom=True)
        delayed_script(old)
    if case == "custom":
        delayed_script(old, "ResKey_Action_88")
        del old[batch.ROOT + "Local.lua"]
        old[batch.RESOURCE] = "mapResource=" + table({**BINDINGS, "ResKey_Action_88": "Friends&Family.lua"})
        old[batch.ROOT + "Friends&Family.lua"] = "-- custom script"
    if case in ("aircraft", "declined"):
        old["mission"] = old["mission"].replace(b'["AddPropAircraft"]={}', b'["AddPropAircraft"]={["NewOption"]=false}')
    if case in ("loadout", "skip_loadout"):
        old["mission"] = old["mission"].replace(b'["fuel"]=10', b'["fuel"]=20')
    if custom_copy:
        old["mission"] = old["mission"].replace(b'"CHAP_MATV"', b'"BRDM-2"')
    original = archive(old)
    if case in ("embedded", "unconfirmed"):
        local = old[batch.ROOT + CONFIG] + defaults[defaults.index("-- ==="):defaults.index("-- Supported maps.")]
        original = archive({**old, batch.ROOT + CONFIG: local})
    current = defaults.encode() if case == "unchanged" else (
        old[batch.ROOT + CONFIG] + defaults[defaults.index("-- ==="):defaults.index("-- Supported maps.")]
    ).replace('"Modern"', '"Coldwar"').encode()
    data = {}
    writes = []
    missions.clear_cache()
    for i, server in enumerate(servers):
        server.is_remote = True
        directory = await server.get_missions_dir()
        data[directory + "/Day_1.0.miz"] = original
        if i == 0:
            config = directory + "/Saves/" + CONFIG
            data[config] = current
            if case == "multi":
                data[directory + "/Night_1.0.miz"] = original

        async def listing(path, *, pattern, **kwargs):
            return [], [p for p in data if p.startswith(path + "/") and p.endswith(pattern.lstrip("*"))]

        async def read(path):
            if path not in data:
                raise FileNotFoundError(path)
            return data[path]

        async def write(path, tmp, *, overwrite):
            writes.append(path)
            assert overwrite == (path in data or path.endswith(".new.json"))
            if (case == "write_failed" and path == config) or (case == "markers_failed" and path.endswith(".new.json")):
                return "FAILED"
            data[path] = b"corrupt" if case == "copy_failed" else Path(tmp).read_bytes()
            return "OK"

        server.node.list_directory = listing
        server.node.read_file = read
        server.node.write_file = write

    async def resolve(request, form, server):
        return types.SimpleNamespace(qualname="add_mission"), None, server.name, foothold_page._load_options(form)

    async def rotate(*args, **kwargs):
        assert b"v1.1" in data[config]
        return types.SimpleNamespace(success=True, message="Next start scheduled.")

    rotation = AsyncMock(side_effect=rotate)
    delayed = case in ("slow_load", "failed_load")
    loading = delayed or two_servers or case in ("load", "later")
    if loading:
        if two_servers:
            servers[1].status = Status.PAUSED
        for server in servers:
            server.players[2] = object()
            scheduler = _enable_load(server, monkeypatch)
        if delayed:
            release_load = asyncio.Event()
            started = asyncio.Event()

            async def load(*args, **kwargs):
                assert config in writes
                started.set()
                await release_load.wait()
                return case != "failed_load"

            server.loadMission.side_effect = load
    else:
        monkeypatch.setattr(foothold_page, "_resolve_rotation", resolve)
        monkeypatch.setattr(foothold_page, "_rotation_action", lambda request: True)
        monkeypatch.setattr(foothold_page.actions_page, "call_action", rotation)
    path = foothold_page.BATCH_PATH
    app = _app(config_dir, servers)
    review_language = case.removeprefix("waypoint_conflict_") if case.startswith("waypoint_conflict_") else None
    if review_language:
        from plugins.foothold.missionwaypoints import WaypointReviewError

        message = "Ground waypoint conflict: {group} / {field}"
        mission_data = {"group": "Red <Beta> & two", "field": "formation_template"}
        monkeypatch.setattr(batch, "review", AsyncMock(side_effect=WaypointReviewError(message, **mission_data)))
    async with asgi_client(app) as http:
        await sign_in(http, "specialk")
        if review_language:
            http.headers["Accept-Language"] = review_language

        async def step(page, **form):
            return await http.post(path, data={"_csrf_token": token_of(page.text),
                                               "batch_id": _hidden(page.text, "batch_id"), **form})

        page = await http.get(path)
        ids = re.findall(r'name="mission_id" value="(\d+)"', page.text)
        assert len(ids) == (3 if case == "multi" else len(servers))
        option = "load" if loading else "autostart"
        selection = {"0.add_rotation": "1", f"0.{option}": "1", "0.launch": ids[0]}
        assert re.findall(r'name="warehouses\.(\d+)" value="1" autocomplete="off">', page.text) == ids
        assert 'name="use_release_warehouses"' not in page.text
        if case in ("warehouses", "multi", "mixed_load"):
            selection[f"warehouses.{ids[1 if case == 'multi' else 0]}"] = "1"
        if two_servers:
            selection.update({"1.add_rotation": "1", "1.load": "1", "1.launch": ids[1]})
        page = await step(page, mission_id=ids, **selection)
        for _ in ids[1:]:
            page = await step(page)
        if case in ("warehouses", "multi", "mixed_load"):
            assert page.text.count("Use warehouses from the new mission") == 1
            assert 'name="warehouses.' not in page.text
            assert sum(call.args[0].name == right["name"] for call in releases.download.await_args_list) == 1
        if review_language:
            from services.webservice import i18n

            translated = i18n.translations_for(review_language).gettext(message)
            assert translated != message
            assert html.escape(translated.format(**mission_data)) in page.text
            assert mission_data["group"] not in page.text
            assert not writes
            rotation.assert_not_awaited()
            return
        assert ("Create updated copies" if custom_copy else "Create verified copies") in page.text and "without a backup" in page.text
        assert ("Custom mission detected" in page.text) == custom_copy
        if custom_copy:
            assert f'name="allow_custom" value="{ids[0]}" required autocomplete="off">' in page.text
            assert "Kept local changes (1)" in page.text and "Truck-1" in page.text
            if case == "skip_custom":
                page = await step(page, create="1")
                assert "Confirm each custom mission update" in page.text and not writes
                rotation.assert_not_awaited()
                return
        assert ("Custom Lua script detected" in page.text) == (case == "custom" or roster)
        assert ("Aircraft customizations detected" in page.text) == (case in ("loadout", "skip_loadout"))
        if case in ("loadout", "skip_loadout"):
            assert "1 aircraft has modified settings." in page.text and "0 player · 1 AI" in page.text
            assert "Fuel" in page.text and "Custom liveries" not in page.text
            assert "Keep my aircraft customizations in the updated mission" in page.text
            assert f'name="keep_aircraft" value="{ids[0]}" required autocomplete="off">' in page.text
            if case == "skip_loadout":
                page = await step(page, create="1")
                assert "Confirm the new aircraft settings" in page.text and not writes
                rotation.assert_not_awaited()
                return
        assert ("New aircraft settings detected" in page.text) == (case in ("aircraft", "declined"))
        if case in ("aircraft", "declined"):
            assert "NewOption = false" in page.text
            assert f'name="keep_aircraft" value="{ids[0]}" required' in page.text
            if case == "declined":
                page = await step(page, create="1")
                assert "Confirm the new aircraft settings" in page.text and not writes
                rotation.assert_not_awaited()
                return
        assert ("Modified embedded Config detected" in page.text) == (case in ("embedded", "unconfirmed"))
        if case in ("embedded", "unconfirmed"):
            assert "1 changed setting" in page.text
            assert f'name="replace_embedded" value="{ids[0]}" required' in page.text
            assert not writes
            if case == "unconfirmed":
                page = await step(page, create="1")
                assert "Confirm replacement" in page.text and not writes
                rotation.assert_not_awaited()
                return
        if case == "custom":
            assert "Friends&amp;Family.lua" in page.text and "Friends&Family.lua" not in page.text
            assert f'name="keep_scripts" value="{ids[0]}" required autocomplete="off">' in page.text
        if roster:
            assert "Aircraft added · 1" in page.text and "Aircraft removed · 1" in page.text
            assert "Local.lua — runs once after 5 s" in page.text
            for name in ("keep_scripts", "keep_roster"):
                assert f'name="{name}" value="{ids[0]}" required autocomplete="off">' in page.text
            if case != "roster":
                key = "keep_scripts" if case == "skip_roster" else "keep_roster"
                page = await step(page, create="1", **{key: ids[0]})
                assert "Confirm the" in page.text and not writes
                rotation.assert_not_awaited()
                return
        assert not writes
        if case == "two_loads":
            gates = [asyncio.Event(), asyncio.Event()]
            for i, server in enumerate(servers):
                async def wait_for_dcs(*args, index=i, **kwargs):
                    await gates[index].wait()
                    return index == 0
                server.loadMission.side_effect = wait_for_dcs
            try:
                choices = {idx + ".load_choice": "yes" for idx in ids}
                page = await asyncio.wait_for(step(page, create="1", **choices), 5)
                page = await asyncio.wait_for(step(page), 5)
                urls = [html.unescape(url) for url in re.findall(r'data-load-status="([^"]+)"', page.text)]
                assert len(urls) == 2 and page.text.count("Open the editor") == 2
                for server in servers:
                    server.loadMission.assert_awaited_once()
                gates[1].set()
                await asyncio.sleep(0)
                assert (await http.get(urls[1])).json()["state"] == "failed"
                assert (await http.get(urls[0])).json()["state"] == "pending"
            finally:
                for gate in gates:
                    gate.set()
            await asyncio.sleep(0)
            assert (await http.get(urls[0])).json()["state"] == "loaded"
            return
        if case == "mixed_load":
            assert page.text.count("People are flying!") == 2
            assert 'data-batch-progress' in page.text and '1 / 2' in page.text
            choices = {ids[0] + ".load_choice": "yes", ids[0] + ".modify_mission": "1"}
            page = await step(page, create="1", **choices)
            assert "Confirm the selected immediate loads" in page.text and not writes
            choices.update({ids[1] + ".load_choice": "later", ids[1] + ".modify_mission": "0"})
            page = await step(page, create="1", **choices)
            assert 'data-advance-batch' in page.text and 'data-batch-progress' in page.text
            assert '2 / 2' in page.text and servers[1].name in page.text
            assert 'data-load-status=' not in page.text
            page = await step(page)
            assert page.status_code == 200 and page.text.count("Open the editor") == 2
            assert 'data-batch-progress' not in page.text
            assert len(re.findall(r'href="[^"]+load_id=', page.text)) == 1
            servers[0].loadMission.assert_awaited_once()
            assert servers[0].loadMission.await_args.kwargs["modify_mission"] is True
            assert not servers[0].on_empty
            servers[1].loadMission.assert_not_awaited()
            assert servers[1].on_empty == dict(method="load", mission_id=2, run_extensions=False, use_orig=True)
            for server, expected in zip(servers, (new, old)):
                with zipfile.ZipFile(io.BytesIO(data[(await server.get_missions_dir()) + "/Day_1.1.miz"])) as copy:
                    assert copy.read("warehouses") == expected["warehouses"]
            return
        if delayed:
            try:
                reply = await asyncio.wait_for(step(page, create="1", **{ids[0]+".load_choice": "yes"}), 5)
                assert reply.status_code == 303
                await asyncio.wait_for(started.wait(), 2)
                editor = await http.get(reply.headers["location"])
                assert editor.status_code == 200 and 'Loading mission in the background' in editor.text
                url = html.unescape(re.search(r'data-load-status="([^"]+)"', editor.text).group(1))
                assert (await http.get(url)).json()["state"] == "pending"
                save = html.unescape(re.search(r'action="([^"]+)" id="foothold-form"', editor.text).group(1))
                stale = await http.post(save, data={"_csrf_token": token_of(editor.text), "server": server.name,
                                                    "config": "Normal", "config_revision": "stale"})
                assert stale.headers["location"] == reply.headers["location"]
                async with asgi_client(app) as other:
                    await sign_in(other, "specialk")
                    assert (await other.get(url)).status_code == 404
            finally:
                release_load.set()
            await asyncio.sleep(0)
            result = (await http.get(url)).json()
            assert result["state"] == ("failed" if case == "failed_load" else "loaded")
            assert bool(result["message"]) == (case == "failed_load")
            refreshed = await http.get(stale.headers["location"])
            assert ("Mission load failed" if case == "failed_load" else "Mission loaded") in refreshed.text
            assert "data-load-status=" not in refreshed.text
            server.loadMission.assert_awaited_once()
            return
        if case in ("load", "later"):
            assert "People are flying!" in page.text and "Load when empty" in page.text
            page = await step(page, create="1")
            assert "Confirm the selected immediate loads" in page.text and not writes
            choice = "yes" if case == "load" else "later"
            page = await step(page, create="1", **{ids[0]+".load_choice": choice, ids[0]+".modify_mission": "0"})
            assert page.status_code == 303 and config in writes
            assert ("load_id=" in page.headers["location"]) == (case == "load")
            if case == "later":
                server.loadMission.assert_not_awaited()
                server.setStartIndex.assert_awaited_once_with(2)
                assert server.on_empty == dict(method="load", mission_id=2, run_extensions=False, use_orig=True)
                server.players.clear()
                from plugins.scheduler.listener import SchedulerListener
                listener = types.SimpleNamespace(plugin=scheduler, log=scheduler.log)
                await SchedulerListener.onServerEmpty.callback(listener, server, {})
                await asyncio.sleep(0)
                assert not server.on_empty
            server.loadMission.assert_awaited_once()
            assert server.loadMission.await_args.kwargs["modify_mission"] is False
            assert server.loadMission.await_args.kwargs["use_orig"] is True
            return
        if case == "stale":
            data[config] = b"-- edited after review\n" + current
        confirmations = {"embedded": {"replace_embedded": ids[0]}, "aircraft": {"keep_aircraft": ids[0]},
                         "loadout": {"keep_aircraft": ids[0]}, "custom": {"keep_scripts": ids[0]},
                         "roster": {"keep_roster": ids[0], "keep_scripts": ids[0]},
                         "custom_copy": {"allow_custom": ids[0]}}
        page = await step(page, create="1", **confirmations.get(case, {}))
        if case in ("warehouses", "next_start"):
            with zipfile.ZipFile(io.BytesIO(data[directory + "/Day_1.1.miz"])) as copy:
                assert copy.read("warehouses") == (new if case == "warehouses" else old)["warehouses"]
            assert data[directory + "/Day_1.0.miz"] == original
        if custom_copy:
            with zipfile.ZipFile(io.BytesIO(data[directory + "/Day_1.1.miz"])) as copy:
                body = copy.read("mission")
                assert b'"BRDM-2"' in body and b'"RED_B"' in body
        if roster:
            with zipfile.ZipFile(io.BytesIO(data[directory + "/Day_1.1.miz"])) as copy:
                assert copy.read(batch.ROOT + "Local.lua") == b"-- preserved verbatim"
                assert b'"Added-1"' in copy.read("mission") and b'"Client10"' not in copy.read("mission")
        if case == "loadout":
            with zipfile.ZipFile(io.BytesIO(data[directory + "/Day_1.1.miz"])) as copy:
                assert b'["fuel"]=20' in copy.read("mission")
        if case == "aircraft":
            with zipfile.ZipFile(io.BytesIO(data[directory + "/Day_1.1.miz"])) as copy:
                assert b'["NewOption"]=false' in copy.read("mission")
        if case == "embedded":
            with zipfile.ZipFile(io.BytesIO(data[directory + "/Day_1.1.miz"])) as copy:
                assert copy.read(batch.ROOT + CONFIG) == defaults.encode()
        for _ in ids[1:]:
            page = await step(page)
        assert not any(p.endswith(".bak") for p in writes)
        for server in servers:
            assert data[(await server.get_missions_dir()) + "/Day_1.0.miz"] == original
        if case in ("stale", "write_failed", "markers_failed", "copy_failed"):
            assert page.status_code == 200 and "Rotation and load skipped" in page.text
            assert data[config].endswith(current)
            assert config not in writes or case == "write_failed"
            rotation.assert_not_awaited()
            return
        if case == "custom":
            with zipfile.ZipFile(io.BytesIO(data[directory + "/Day_1.1.miz"])) as copy:
                assert copy.read(batch.ROOT + "Friends&Family.lua") == b"-- custom script"
        assert rotation.await_count == (2 if case == "multi" else 1)
        assert rotation.await_args.kwargs["path"] == "Day_1.1.miz"
        assert rotation.await_args.kwargs["autostart"] and not rotation.await_args.kwargs["load"]
        assert writes.count(config) == (0 if case == "unchanged" else 1)
        if case == "multi":
            assert page.status_code == 200 and page.text.count("Open the editor") == 2
            assert data[(await servers[1].get_missions_dir()) + "/Saves/" + CONFIG] == defaults.encode()
            for server, stem, expected in ((servers[0], "Day", old), (servers[0], "Night", new),
                                           (servers[1], "Day", old)):
                with zipfile.ZipFile(io.BytesIO(data[(await server.get_missions_dir()) + f"/{stem}_1.1.miz"])) as copy:
                    assert copy.read("warehouses") == expected["warehouses"]
        else:
            assert page.status_code == 303 and "config=Normal" in page.headers["location"]
            editor = await http.get(page.headers["location"])
            assert editor.status_code == 200 and "Next start scheduled" in editor.text
            assert ("data-new-items=" in editor.text) == (case != "unchanged")
            if case == "next_start":
                assert "Mark additions as reviewed" in editor.text
                server.node.remove_file = AsyncMock(side_effect=data.pop)
                post = dict(_csrf_token=token_of(editor.text), server=server.name, config="Normal",
                            config_revision="stale", review_additions="1")
                await http.post(foothold_page.SAVE_PATH, data=post)
                server.node.remove_file.assert_not_awaited()
                post["config_revision"] = hashlib.sha256(data[config]).hexdigest()
                reply = await http.post(foothold_page.SAVE_PATH, data=post)
                assert reply.status_code == 303 and config + ".new.json" not in data
                editor = await http.get(reply.headers["location"])
                assert "data-new-items=" not in editor.text and writes.count(config) == 1
        if case != "unchanged":
            assert b'Era = "Coldwar"' in data[config] and b"PvP = false" in data[config]


@pytest.mark.asyncio
async def test_leaving_a_category_only_reviews_its_own_config_fields(config_dir, monkeypatch):
    a, b = _cluster()
    normal, ww2 = (missions.ConfigTarget(name) for name in ("Normal", "WW2"))
    config = await missions.saves_path(a, normal)
    other = await missions.saves_path(a, ww2)
    lua = (SYNTHETIC + '\n-- @gui label="RED CAP Templates" editor="checkboxTable"\n'
           'RedCapPlaneEnabled = {\n    ["Mirage F1EE"] = true,\n}\n'
           '-- @gui label="BLUE CAP Templates" editor="checkboxTable"\n'
           'BlueCapPlaneEnabled = {\n    ["Two"] = false,\n}\n').encode()
    revision = hashlib.sha256(lua).hexdigest()
    additions = {"RedCapPlaneEnabled": ["Mirage F1EE"], "BlueCapPlaneEnabled": ["Two"], "Era": []}
    markers = json.dumps({revision: additions}).encode()
    files = {config: lua, config + ".new.json": markers, other + ".new.json": markers}

    async def read(path):
        if path not in files:
            raise FileNotFoundError(path)
        return files[path]

    async def write(path, source, *, overwrite):
        assert path == config + ".new.json" and overwrite
        files[path] = Path(source).read_bytes()
        return "OK"

    a.node.read_file = read
    a.node.write_file = AsyncMock(side_effect=write)
    a.node.remove_file = AsyncMock(side_effect=files.pop)
    monkeypatch.setattr(foothold_page.weaponcatalog, "load", AsyncMock(return_value=()))
    async with asgi_client(_app(config_dir, [a, b])) as http:
        await sign_in(http, "specialk")
        url = foothold_page.EDITOR_PATH + f"?server={a.name}&config=Normal"
        editor = await http.get(url)
        assert editor.text.count("data-new-items=") == 3
        post = dict(_csrf_token=token_of(editor.text), server=a.name, config="Normal",
                    config_revision="stale", review_additions="1",
                    review_key=["RedCapPlaneEnabled", "BlueCapPlaneEnabled"])
        assert not (await http.post(foothold_page.SAVE_PATH, data=post)).json()["ok"]
        a.node.write_file.assert_not_awaited()
        post["config_revision"] = revision
        a.node.write_file.side_effect = OSError("marker write refused")
        assert not (await http.post(foothold_page.SAVE_PATH, data=post)).json()["ok"]
        assert files[config + ".new.json"] == markers
        a.node.write_file.side_effect = write
        reply = await http.post(foothold_page.SAVE_PATH, data=post)
        assert reply.status_code == 200 and reply.json()["ok"]
        assert missions.pending_items(files[config + ".new.json"], revision) == {"Era": []}
        assert (await http.post(foothold_page.SAVE_PATH, data=post)).json()["ok"]
        assert a.node.write_file.await_count == 2  # refused, saved, no duplicate write
        assert (await http.get(url)).text.count("data-new-items=") == 1
        post["review_key"] = ["Era"]
        reply = await http.post(foothold_page.SAVE_PATH, data=post)
        assert reply.json()["ok"] and config + ".new.json" not in files
        assert "data-new-items=" not in (await http.get(url)).text
        assert files == {config: lua, other + ".new.json": markers}
        assert not b.node.writes


@pytest.mark.asyncio
async def test_the_page_registers_nav_setup_and_its_capabilities(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    items = [item for item in app.state.webui_registrar.nav
             if item.capability == foothold_page.CAPABILITY_VIEW]
    assert items, "foothold contributed no nav item"
    item = items[0]
    assert item.group == "Setup"
    assert item.url == foothold_page.PICKER_PATH
    assert item.label == foothold_page.NAV_LABEL
    assert item.available() is True
    declared = foothold_page.capabilities()
    assert set(declared.values()) == {foothold_page.CAPABILITY_VIEW,
                                      foothold_page.CAPABILITY_WRITE}
    for name in (foothold_page.CAPABILITY_VIEW, foothold_page.CAPABILITY_WRITE):
        assert permissions.roles_for_capability(name) == ("Admin", "DCS Admin")
        assert permissions.scope_grants(name) is True
    from services.webservice.pages import access as access_page
    grouped = {cap for _label, members in access_page.GROUPS for cap in members}
    for name in (foothold_page.CAPABILITY_VIEW, foothold_page.CAPABILITY_WRITE):
        assert name in grouped
        assert access_page.DESCRIPTIONS.get(name)


@pytest.mark.asyncio
async def test_a_scoped_manager_reaches_the_page_and_sees_only_their_server(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    seam.missions_by_server[b.name] = [_mission("Foothold Syria v6.5.1.miz", release="v6.5.1",
                                                active=False)]
    app = _app(config_dir, [a, b])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        page = await http.get(foothold_page.PICKER_PATH)
    assert page.status_code == 200, page.text[:500]
    body = html.unescape(page.text)
    assert a.name in body
    assert b.name not in body, "an out-of-scope server is drawn in the tree"
    assert "growler" not in body, "an out-of-scope node is drawn"
    assert "DCS Dedicated" not in body, "an out-of-scope instance is drawn"
    assert "Syria Host" not in body  # scope line names the resolved token, not a hardcoded one


@pytest.mark.asyncio
async def test_the_picker_lists_in_scope_servers_only_for_an_admin_too(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [
        _mission(),
        _mission("Foothold Syria v6.5.1.miz", release="v6.5.1", active=False),
    ]
    seam.missions_by_server[b.name] = [_mission("Foothold Caucasus v6.7.2.miz", release="v6.7.2")]
    app = _app(config_dir, [a, b])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.PICKER_PATH + "?manage=1")
    body = html.unescape(page.text)
    assert page.status_code == 200
    assert a.name in body and b.name in body
    assert "v6.7.2" in body and "v6.5.1" in body
    assert foothold_page.OLDER_RELEASE in body
    assert foothold_page.ACTIVE_NOW in body
    assert "Missing" in body and "Foothold Config.lua" in body


@pytest.mark.asyncio
async def test_picker_existing_copy_matches_destination_and_stamps(config_dir, monkeypatch):
    from dataclasses import replace

    seam = Seam().install(monkeypatch)
    server, _ = _cluster()
    old = "Foothold_Ko_6.7.2_Modern_ICAO_ENBO.miz"
    active = "Foothold_Ko_6.7.7_Modern.miz"
    copied = old.replace("6.7.2", "6.7.8")
    target = replace(_mission(copied, release="v6.7.8", active=False), map="Kola")
    rows = [replace(_mission(old, active=False), map="Kola"),
            replace(_mission(active, release="v6.7.7"), map="Kola"), target]
    seam.missions_by_server[server.name] = rows
    app = _app(config_dir, [server])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        async def statuses():
            page = await http.get(foothold_page.PICKER_PATH, params={"server": server.name, "manage": 1})
            assert page.status_code == 200
            return re.findall(r'data-copy-releases="([^"]*)"', page.text)

        assert await statuses() == ["v6.7.8", "", ""]
        rows[2] = replace(target, relative_path=copied.upper())
        assert await statuses() == ["v6.7.8", "", ""]
        for other in (replace(target, relative_path="Archive/" + copied), replace(target, map="Caucasus"),
                      replace(target, mission_version="v6.7.7"), replace(target, config_entry="l10n/DEFAULT/Foothold Config WW2.lua")):
            rows[2] = other
            assert await statuses() == ["", "", ""]


@pytest.mark.asyncio
async def test_picker_matches_only_stamped_missions_and_shares_verified_catalog(config_dir, monkeypatch):
    from dataclasses import replace
    from plugins.foothold import missionbatch as batch, releases
    from test_foothold_missionbatch import BINDINGS, entries, package

    seam = Seam().install(monkeypatch)
    server, _ = _cluster()
    old = _mission("Foothold_Ko_6.7.2_Modern_ICAO_ENBO.miz", active=False)
    seam.missions_by_server[server.name] = [
        replace(old, map="Kola"), replace(_mission(), mission_version="v6.7.1"),
        replace(_mission("Foothold_Ko_6.7.2.miz", release="", active=False), map="")]
    _, left = package("v6.7.2", entries("v6.7.2"))
    _, right = package("v6.7.8", entries("v6.7.8", True))
    row = dict(source=left, target=right, map="Kola",
               change=dict(planes=1, vehicles=1, zones=1, moose="ResKey_Action_1", scripts=BINDINGS))
    raw = json.dumps(dict(schema=2, release="v6.7.8", transitions=[row])).encode()
    url = releases.RELEASE_URL + "/download/v6.7.8/"
    asset = releases.ReleaseAsset(batch.LAYOUT_MANIFEST, url + batch.LAYOUT_MANIFEST, len(raw), hashlib.sha256(raw).hexdigest())
    target = releases.ReleaseAsset(right["name"], url + right["name"], right["size"], right["sha256"])
    release = releases.Release("v6.7.8", {asset.name: asset, target.name: target})
    latest, download = AsyncMock(return_value=release), AsyncMock(return_value=raw)
    monkeypatch.setattr(releases, "latest", latest)
    monkeypatch.setattr(releases, "download", download)
    app = _app(config_dir, [server])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.PICKER_PATH, params={"server": server.name, "manage": 1})
        assert 'data-mission-release="v6.7.2" data-map="Kola"' in page.text
        assert 'data-mission-release="v6.7.2" data-map=""' in page.text
        assert page.text.count('data-mission-release=') == 2  # Ignore filename-only hints.
        await http.get(foothold_page.LATEST_PATH)
        download.assert_not_called()

        async def lookup():
            return (await http.get(foothold_page.LATEST_PATH, params={"missions": 1, "active": "v6.7.8"})).json()

        info = await lookup()
        assert info["status"] == "current" and info["matches"] == [["v6.7.2", "Kola"]]
        assert info["available"] == "Update available · v6.7.8"
        assert ("v6.7.2", "Kola") in await batch.release_catalog(release)
        download.assert_awaited_once_with(asset, max_bytes=batch.MAX_MANIFEST)
        latest.return_value = releases.Release("v6.7.8", {})
        assert (await lookup())["matches"] == []
        latest.return_value = releases.Release("v6.7.8", {}, frozenset({asset.name}))
        assert (await lookup())["matches"] is None
        latest.return_value = replace(release)
        download.return_value = b"bad manifest"
        assert (await lookup())["matches"] is None
        download.return_value = raw
        assert (await lookup())["matches"] == info["matches"]


@pytest.mark.asyncio
async def test_picker_keeps_management_open_and_checks_only_active_release(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission(release="v6.7.9"), _mission("Old.miz", release="v6.5.3", active=False)]
    latest = AsyncMock(return_value=foothold_page.releases.Release("v6.7.9", {}))
    monkeypatch.setattr(foothold_page.releases, "latest", latest)
    app = _app(config_dir, [a, b])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        folded = await http.get(foothold_page.PICKER_PATH)
        assert 'data-active=""' in folded.text
        assert 'Nevada%20Poker%20Night&amp;manage=1' not in folded.text
        page = await http.get(foothold_page.PICKER_PATH, params={"server": a.name, "manage": 1})
        assert 'Nevada%20Poker%20Night&amp;manage=1' in page.text
        assert 'data-active="v6.7.9"' in page.text
        latest.assert_not_called()
        async def status(active):
            return (await http.get(foothold_page.LATEST_PATH, params={"active": active})).json()["status"]
        assert await status("v6.7.9") == "current"
        assert await status("") == "latest"
        assert await status("v6.7.10") == "latest"
        latest.return_value = foothold_page.releases.Release("v6.7.10", {})
        assert await status("v6.7.9") == "available"
        latest.side_effect = ValueError("offline")
        assert await status("") == "unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["disk", "rotation", "both", "joined", "active", "changed", "loading", "tampered",
                                  "reordered", "permission", "duplicate", "missing"])
async def test_picker_removes_only_the_confirmed_mission(config_dir, tmp_path, monkeypatch, case):
    from importlib import import_module

    # Register real bot actions after the suite's per-test action registry reset.
    import_module("plugins.mission.actions")
    import_module("plugins.foothold.actions")
    seam = Seam().install(monkeypatch)
    server, _ = _cluster()
    old = _mission("Old.miz", active=False)
    current = _mission()
    hidden = _mission("Old[1].miz", active=False)
    seam.missions_by_server[server.name] = [current, old, hidden]
    original = _foothold_miz(tmp_path)
    server.node.read_file = AsyncMock(return_value=original)
    server.node.remove_file = AsyncMock()
    server.getAllMissionFiles = AsyncMock(return_value=[(old.path, old.path), (current.path, current.path)])
    server.get_current_mission_file = AsyncMock(return_value=current.path)
    server.getStartIndex = AsyncMock(return_value=1)
    rotated = case in ("rotation", "both", "reordered", "duplicate")
    rotation = [current.path] + ([old.path.replace("/Old", "/.dcssb/Old")] if rotated else [])
    server.getMissionList = AsyncMock(return_value=rotation)
    server.deleteMission = AsyncMock(return_value=[current.path])
    app = _app(config_dir, [server])
    async with asgi_client(app) as http:
        await sign_in(http, "specialk")
        params = dict(server=server.name, manage=1)
        picker = await http.get(foothold_page.PICKER_PATH, params=params)
        assert picker.status_code == 200
        assert picker.text.count("&amp;remove=") == 1
        assert ("Remove mission…" if rotated else "Delete mission…") in picker.text
        page = await http.get(foothold_page.PICKER_PATH, params=dict(params, remove=old.name))
        assert page.status_code == 200
        dialog = page.text.split('<dialog id="fh-removal"', 1)[1].split('</dialog>')[0]
        form = {k: html.unescape(v) for k, v in re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', dialog)}
        assert form["index"] == ("2" if rotated else "0")
        assert " checked" not in dialog
        assert (" required" in dialog) is not rotated
        assert not server.node.remove_file.called and not server.deleteMission.called
        if not rotated:
            assert (await http.post(foothold_page.REMOVE_PATH, data=form)).status_code == 400
            assert (await http.post(foothold_page.REMOVE_PATH, data=dict(form, index="00"))).status_code == 400
        if case != "rotation":
            form["delete_from_disk"] = "1"
        if case == "joined":
            rotation.append(old.path.replace("/Old", "/.dcssb/Old"))
        elif case == "active":
            server.get_current_mission_file.return_value = old.path.replace("/Old", "/.dcssb/Old")
        elif case == "loading":
            server.status = Status.LOADING
        elif case == "changed":
            server.node.read_file.return_value = original + b"changed"
        elif case == "tampered":
            form["name"] = current.name
        elif case == "reordered":
            rotation.reverse()
        elif case == "duplicate":
            rotation.append(old.path)
        elif case == "permission":
            monkeypatch.setattr(foothold_page, "_mission_action", lambda request, key: None)
        elif case == "missing":
            seam.missions_by_server[server.name] = [current]
        response = await http.post(foothold_page.REMOVE_PATH, data=form)
        assert response.status_code == (403 if case in ("tampered", "permission") else 303), response.text[:300]
        if response.status_code == 303:
            assert "manage=1" in response.headers["location"]
            assert (await http.post(foothold_page.REMOVE_PATH, data=form)).status_code == 403
        if case in ("rotation", "both"):
            server.deleteMission.assert_awaited_once_with(2)
        else:
            server.deleteMission.assert_not_called()
        paths = [call.args[0].replace("\\", "/") for call in server.node.remove_file.await_args_list]
        if case in ("disk", "both"):
            backup = old.path.replace("/Old", "/.dcssb/Old")
            assert len(paths) == 3 and set(paths) == {old.path, backup, backup + ".orig"}
        else:
            assert not paths


@pytest.mark.asyncio
async def test_an_out_of_scope_url_answers_the_console_404_not_403(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    seam.missions_by_server[b.name] = [_mission("Other.miz")]
    app = _app(config_dir, [a, b])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        picker = await http.get(foothold_page.PICKER_PATH + "?server=" + b.name)
        editor = await http.get(foothold_page.EDITOR_PATH + "?server=" + b.name + "&mission=Other.miz")
        unknown = await http.get(foothold_page.EDITOR_PATH + "?server=No Such Server&mission=x.miz")
    assert picker.status_code == 404
    assert editor.status_code == 404
    assert unknown.status_code == 404
    assert editor.text == unknown.text, "out-of-scope and unknown must answer the same body"


@pytest.mark.asyncio
async def test_the_editor_renders_sections_and_fields_from_the_config(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.EDITOR_PATH + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
    assert page.status_code == 200, page.text[:600]
    body = html.unescape(page.text)
    for expected in ("Mission options", "PvP settings", "Frequencies", "Ground Units", "F10 Map"):
        assert expected in body
    order = [body.index(name) for name in ("Mission options", "Ground Units", "AI Flights",
                                           "F10 Map", "PvP settings", "Frequencies")]
    assert order == sorted(order), "sections are not in the Manager's order"
    assert "Help prose for Era." in body
    assert 'class="cfg-q"' in body and 'aria-controls="h-sec-mission-options-era"' in body
    assert 'name="f.Era"' in body
    # FootholdLocale carries metadata choices that override @gui validValues
    assert 'name="f.FootholdLocale"' in body
    assert '<option value=""EN"" selected>' in body
    assert '<option value=""DE"">' in body
    assert foothold_page.ON_WORD in body and foothold_page.OFF_WORD in body
    assert 'min="1.0"' in body and 'max="10.0"' in body
    assert 'data-lock-note hidden><strong>Locked</strong>' in body
    assert '["Era", "modern"]' in body
    assert foothold_page.NO_PENDING in body
    assert f"Editing <b>{a.instance.name}</b> · <b>{a.name}</b>" in body.split('class="cfg-foot"', 1)[1]
    assert foothold_page.VALIDATE in body and foothold_page.RESTORE in body
    assert foothold_page.SAVE in body
    assert 'class="cfg-save btn" type="submit" formaction="/foothold/save" disabled' in body
    assert "Tanker radios" in body
    assert "Frequency MHz" in body and "TACAN (Y)" in body
    assert 'name="tf.TankerRadioSettings.1.frequencyMHz"' in body
    assert 'name="rm.TankerRadioSettings"' not in body
    assert foothold_page.TABLE_ADD in body and foothold_page.TABLE_REMOVE in body
    assert 'name="t.RedTemplateEnabled.1"' in body
    assert '<td title="SA-2">SA-2' in body
    # a table without a field spec is the plain value table: each cell is an editable input
    assert "Warehouse limits" in body
    assert 'name="tv.WarehouseLimits.1" value="100"' in body
    assert 'name="tv.WarehouseLimits.2" value="50"' in body


@pytest.mark.asyncio
async def test_switch_instance_is_absent_with_both_configs_on_one_instance(config_dir, monkeypatch):
    Seam().install(monkeypatch)
    server, _ = _cluster()
    server.node.list_directory = AsyncMock(return_value=([], ["Foothold Config.lua", "Foothold Config WW2.lua"]))
    app = _app(config_dir, [server])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        for variant in ("Normal", "WW2"):
            page = await http.get(foothold_page.EDITOR_PATH, params=dict(server=server.name, config=variant))
            assert page.status_code == 200 and 'id="foothold-form"' in page.text
            assert "Switch instance" not in page.text and "fh-instance-switch" not in page.text
    server.node.list_directory.assert_not_awaited()


@pytest.mark.asyncio
async def test_switch_instance_only_offers_existing_in_scope_configs(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    server, outside = _cluster()
    other = FakeServer("Other & Co", ["Host A"], instance="DCS Other")
    empty = FakeServer("Empty", ["Host A"], instance="DCS Empty")
    broken = FakeServer("Offline", ["Host A"], instance="DCS Offline")
    seam.missions_by_server[server.name] = [_mission()]
    outside.node.list_directory = AsyncMock(return_value=([], ["Foothold Config.lua"]))
    broken.node.list_directory = AsyncMock(side_effect=OSError("unavailable"))
    app = _app(config_dir, [server, outside, other, empty, broken])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        params = dict(server=server.name, config="Normal")
        first = await http.get(foothold_page.EDITOR_PATH, params=params)
        assert first.status_code == 200 and "fh-instance-switch" not in first.text
        other.node.list_directory = AsyncMock(return_value=([], ["Foothold Config WW2.lua", "Foothold Config.lua"]))
        for target in (params, dict(server=server.name, mission=_mission().name)):
            page = await http.get(foothold_page.EDITOR_PATH, params=target)
            menu = html.unescape(page.text.split('id="fh-instance-switch">')[1].split("</template>")[0])
            assert server.name in menu and "✓ Normal" in menu
            assert other.name in menu and "DCS Other" in menu
            assert all(s.name not in menu for s in (outside, empty, broken))
            urls = re.findall(r'data-config-review-url="([^"]+)"', menu)
            assert len(urls) == 2
            for url, variant in zip(urls, ("Normal", "WW2")):
                destination = await http.get(url)
                assert _hidden(destination.text, "server") == other.name
                assert _hidden(destination.text, "config") == variant
                footer = destination.text.split('class="cfg-foot"', 1)[1]
                assert "Editing <b>DCS Other</b> · <b>Other &amp; Co</b>" in footer
    outside.node.list_directory.assert_not_awaited()
    assert not seam.writes


@pytest.mark.asyncio
async def test_a_save_writes_only_the_saves_file_through_write_target(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        page = await http.get(foothold_page.EDITOR_PATH + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        token = token_of(page.text)
        reply = await http.post(
            foothold_page.SAVE_PATH,
            data={"_csrf_token": token, "config_revision": seam.revision,
                  "server": a.name,
                  "mission": "Foothold Afghanistan v6.7.2.miz", "f.Era": '"Vietnam"',
                  "t.RedTemplateEnabled.2": "1"})
    assert reply.status_code == 303, reply.text[:400]
    assert len(seam.writes) == 1, f"write_target was called {len(seam.writes)} times"
    server_name, mission_name, text = seam.writes[0]
    assert server_name == a.name
    assert mission_name == "Foothold Afghanistan v6.7.2.miz"
    assert 'Era = "Vietnam"' in text, "the edited scalar did not reach the Saves text"
    assert '["SA-3"] = true' in text, "the toggled table row did not reach the Saves text"
    assert a.node.writes == [], "the editor wrote through the node directly (miz/other path)"
    assert urlsplit(reply.headers["location"]).path == foothold_page.EDITOR_PATH


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [{"config": "Normal"}, {"config": "WW2"},
                                    {"mission": "Foothold Afghanistan v6.7.2.miz"}])
async def test_inline_save_returns_fresh_controls_and_rejects_stale_drafts(config_dir, monkeypatch, target):
    seam = Seam().install(monkeypatch)
    server, _ = _cluster()
    seam.missions_by_server[server.name] = [_mission()]
    app = _app(config_dir, [server])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        params = dict(server=server.name, **target)
        editor = await http.get(foothold_page.EDITOR_PATH, params=params)
        draft = dict(params, _csrf_token=token_of(editor.text), config_revision=seam.revision)
        headers = {"Accept": "application/json", "Accept-Encoding": "gzip"}

        async def save(value):
            response = await http.post(foothold_page.SAVE_PATH, headers=headers,
                                       data={**draft, "f.BoundedNumber": value})
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            if response.json()["ok"]:
                assert response.headers.get("content-encoding", "identity") == headers["Accept-Encoding"]
            return response.json()

        invalid = await save("42")
        assert not invalid["ok"] and invalid["message"] and not seam.writes
        saved = await save("7")
        assert saved["ok"] and "BoundedNumber = 7" in seam.text
        fragment = saved["form"]
        assert 'id="foothold-form"' in fragment and "<html" not in fragment and "<script" not in fragment
        assert f"Editing <b>{server.instance.name}</b> · <b>{server.name}</b>" in html.unescape(fragment)
        assert _hidden(fragment, "config_revision") == seam.revision != draft["config_revision"]
        for key, value in target.items():
            assert _hidden(fragment, key) == value
        assert re.search(r'name="f.BoundedNumber"[^>]+value="7"', fragment)
        stale = await save("8")
        assert not stale["ok"] and stale["message"] == foothold_page.STALE_CONFIG
        assert len(seam.writes) == 1
        headers["Accept-Encoding"] = "identity"
        draft.update(config_revision=_hidden(fragment, "config_revision"), _csrf_token=token_of(fragment))
        assert (await save("8"))["ok"] and "BoundedNumber = 8" in seam.text
        assert len(seam.writes) == 2


@pytest.mark.asyncio
async def test_the_missing_saves_state_renders_one_create_action(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    seam.present = False
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission(saves_present=False)]
    app = _app(config_dir, [a, b])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        page = await http.get(foothold_page.EDITOR_PATH + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        body = html.unescape(page.text)
        assert page.status_code == 200
        assert 'class="card cfg-missing"' in body
        assert foothold_page.CREATE_BUTTON in body
        assert "is not created yet." in body
        assert "cfg-tools" not in body and "cfg-split" not in body
        assert 'name="f.Era"' not in body
        token = token_of(page.text)
        reply = await http.post(foothold_page.CREATE_PATH,
                                data={"_csrf_token": token, "server": a.name,
                                      "mission": "Foothold Afghanistan v6.7.2.miz"})
    assert reply.status_code == 303
    assert len(seam.writes) == 1
    _, _, text = seam.writes[0]
    assert text.startswith("-- Foothold release: v6.7.2")


@pytest.mark.asyncio
async def test_the_write_routes_require_foothold_write(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    monkeypatch.setitem(permissions.CAPABILITIES, foothold_page.CAPABILITY_WRITE, ("Admin",))
    stub_identity({"DCS Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.EDITOR_PATH + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        assert page.status_code == 200, "a view-only caller lost the editor"
        token = token_of(page.text)
        form = {"_csrf_token": token, "config_revision": seam.revision, "server": a.name,
                "mission": "Foothold Afghanistan v6.7.2.miz", "f.Era": "Syria"}
        save = await http.post(foothold_page.SAVE_PATH, data=form)
        validate = await http.post(foothold_page.VALIDATE_PATH, data=form)
        create = await http.post(foothold_page.CREATE_PATH, data={k: v for k, v in form.items() if k != "f.Era"})
    assert save.status_code == 403
    assert validate.status_code == 403
    assert create.status_code == 403
    assert seam.writes == []


class _Form(dict):
    """The minimal form surface _apply_form reads."""

    def getlist(self, name):
        value = self.get(name)
        if isinstance(value, list):
            return list(value)
        return [] if value is None else [value]


def test_a_posted_change_to_a_disabled_setting_is_ignored():
    doc = configdoc.parse(SYNTHETIC)
    text, errors = foothold_page._apply_form(
        doc, _Form({"f.LockedField": "1", "t.LockedTemplates.1": "1"}))
    assert errors == []
    assert text == doc.text
    assert "LockedField = false" in text
    assert '["One"] = false' in text


def test_flipping_the_condition_source_lets_the_posted_disabled_values_apply():
    doc = configdoc.parse(SYNTHETIC)
    text, errors = foothold_page._apply_form(
        doc, _Form({"f.Era": '"Coldwar"', "f.LockedField": "1", "t.LockedTemplates.1": "1"}))
    assert errors == []
    assert 'Era = "Coldwar"' in text
    assert "LockedField = true" in text
    assert '["One"] = true' in text


@pytest.mark.asyncio
async def test_saving_a_disabled_setting_leaves_the_file_unchanged(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        page = await http.get(foothold_page.EDITOR_PATH + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        token = token_of(page.text)
        reply = await http.post(foothold_page.SAVE_PATH,
                                data={"_csrf_token": token, "config_revision": seam.revision,
                                      "server": a.name,
                                      "mission": "Foothold Afghanistan v6.7.2.miz",
                                      "f.LockedField": "1", "t.LockedTemplates.1": "1"})
    assert reply.status_code == 303
    assert len(seam.writes) == 1
    assert seam.writes[0][2] == SYNTHETIC


@pytest.mark.asyncio
async def test_saving_after_flipping_the_condition_writes_the_posted_value(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        page = await http.get(foothold_page.EDITOR_PATH + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        token = token_of(page.text)
        reply = await http.post(foothold_page.SAVE_PATH,
                                data={"_csrf_token": token, "config_revision": seam.revision,
                                      "server": a.name,
                                      "mission": "Foothold Afghanistan v6.7.2.miz",
                                      "f.Era": '"Coldwar"', "f.LockedField": "1",
                                      "t.LockedTemplates.1": "1"})
    assert reply.status_code == 303
    assert len(seam.writes) == 1
    text = seam.writes[0][2]
    assert 'Era = "Coldwar"' in text
    assert "LockedField = true" in text
    assert '["One"] = true' in text


@pytest.mark.asyncio
async def test_saving_a_number_outside_gui_bounds_shows_the_error_banner(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        page = await http.get(foothold_page.EDITOR_PATH + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        token = token_of(page.text)
        reply = await http.post(foothold_page.SAVE_PATH,
                                data={"_csrf_token": token, "config_revision": seam.revision,
                                      "server": a.name,
                                      "mission": "Foothold Afghanistan v6.7.2.miz",
                                      "f.BoundedNumber": "99999"})
        assert reply.status_code == 303
        after = await http.get(reply.headers["location"])
    assert seam.writes == [], "an out-of-range value must not reach the Saves file"
    assert after.status_code == 200
    body = html.unescape(after.text)
    assert '<div class="notice bad" role="status">' in body
    assert "BoundedNumber: 99999 is above the maximum 10" in body


@pytest.mark.asyncio
async def test_a_node_read_error_renders_an_error_band_not_the_empty_sentence(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.fail_servers.add(a.name)
    app = _app(config_dir, [a])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.PICKER_PATH + "?manage=1")
    assert page.status_code == 200, page.text[:500]
    body = html.unescape(page.text)
    assert foothold_page.MISSION_LIST_FAILED in body
    assert '<div class="notice" role="status">' in body
    assert foothold_page.NO_MISSIONS not in body


@pytest.mark.asyncio
async def test_an_empty_missions_folder_keeps_the_empty_sentence(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = []
    app = _app(config_dir, [a])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.PICKER_PATH + "?manage=1")
    assert page.status_code == 200, page.text[:500]
    body = html.unescape(page.text)
    assert foothold_page.NO_MISSIONS in body
    assert foothold_page.MISSION_LIST_FAILED not in body


@pytest.mark.asyncio
async def test_an_empty_scope_renders_the_pick_empty_state(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    app = _app(config_dir, [a, b])
    stub_identity({"Admin"}, scope=Scope.restricted(set()))
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.PICKER_PATH)
    assert page.status_code == 200, page.text[:500]
    body = html.unescape(page.text)
    assert 'class="card pick-empty"' in body
    assert foothold_page.SERVERS_EMPTY in body
    assert 'class="pick"' not in body
    assert 'name="server"' not in body


@pytest.mark.asyncio
async def test_the_scoped_manager_sees_the_scoped_caption(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        page = await http.get(foothold_page.PICKER_PATH)
    assert page.status_code == 200, page.text[:500]
    body = html.unescape(page.text)
    assert '<span class="tag">1 node(s) · 1 server(s) in your scope</span>' in body
    assert "Host A" in body


def _table_for(body: str, key: str) -> str:
    start = body.index(f'data-table-key="{key}"')
    return body[start:body.index("</table>", start)]


@pytest.mark.asyncio
async def test_table_editors_drop_the_selection_column_and_mark_rows(
        config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(
            foothold_page.EDITOR_PATH
            + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
    assert page.status_code == 200, page.text[:600]
    body = html.unescape(page.text)

    assert not re.search(r'<input[^>]*name="rm\.', body)
    assert 'data-select-all' not in body
    assert '<th class="c"><input' not in body
    for key in ("RedTemplateEnabled", "TankerRadioSettings", "WarehouseLimits"):
        table = _table_for(body, key)
        assert re.search(r'<tr data-row-index="1" tabindex="0"', table)
        assert 'data-row-index="2"' in table
        assert re.search(r'data-rm-selected disabled>Remove selected<', body)
    # Editable tables in SYNTHETIC: LockedTemplates, RedTemplateEnabled, TankerRadioSettings,
    # WarehouseLimits and StartupFunds.
    assert body.count('data-rm-selected disabled') == 5


_RESTORE_NOW = (
    "-- Foothold release: v6.7.2\n"
    "-- Foothold mission version: v6.7.2\n"
    "-- Foothold map: Afghanistan\n"
    "\n"
    "-- ============================================================================\n"
    "-- Mission options\n"
    "-- ============================================================================\n"
    "\n"
    'Era = "Modern"\n'
    "PvP = false\n"
    "StartNormal = true\n"
)


def _restore_choices(page_text: str) -> dict[str, str]:
    text = html.unescape(page_text)
    pairs = re.findall(r'<input type="checkbox" name="restore_value" value="(\d+)">\s*([^<]+)', text)
    return {label.strip(): value for value, label in pairs}


def _hidden(page_text: str, name: str) -> str:
    text = html.unescape(page_text)
    match = re.search(r'<input type="hidden" name="%s" value="([^"]*)"' % re.escape(name), text)
    assert match, f"no hidden input {name}"
    return match.group(1)


@pytest.mark.asyncio
async def test_every_foothold_write_route_is_declared_under_foothold_write():
    declared = foothold_page.capabilities()
    for path in (foothold_page.CREATE_PATH, foothold_page.VALIDATE_PATH,
                 foothold_page.SAVE_PATH, foothold_page.RESTORE_PATH,
                 foothold_page.UPDATES_PATH, foothold_page.UPLOAD_PATH,
                 foothold_page.PRESETS_PATH, foothold_page.IMPORT_PATH):
        assert declared[path] == foothold_page.CAPABILITY_WRITE, path


@pytest.mark.asyncio
async def test_the_new_write_routes_require_foothold_write(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    monkeypatch.setitem(permissions.CAPABILITIES, foothold_page.CAPABILITY_WRITE, ("Admin",))
    stub_identity({"DCS Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.EDITOR_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        assert page.status_code == 200
        token = token_of(page.text)
        form = {"_csrf_token": token, "server": a.name,
                "mission": "Foothold Afghanistan v6.7.2.miz",
                "config_revision": seam.revision or "0" * 64}
        replies = []
        for path in (foothold_page.RESTORE_PATH, foothold_page.PRESETS_PATH,
                     foothold_page.IMPORT_PATH, foothold_page.UPDATES_PATH,
                     foothold_page.UPLOAD_PATH):
            replies.append((path, (await http.post(path, data=form)).status_code))
    assert all(code == 403 for _path, code in replies), replies
    assert seam.writes == [] and seam.presets == {}


@pytest.mark.asyncio
async def test_restore_route_restores_only_the_selected_setting(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    seam.text = _RESTORE_NOW
    seam.defaults_text = (_RESTORE_NOW.replace('"Modern"', '"Vietnam"')
                          .replace("PvP = false", "PvP = true")
                          .replace("StartNormal = true", "StartNormal = false"))
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.RESTORE_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        assert page.status_code == 200, page.text[:500]
        choices = _restore_choices(page.text)
        era = next(value for label, value in choices.items() if label.endswith("Era"))
        token = token_of(page.text)
        reply = await http.post(foothold_page.RESTORE_PATH, data={
            "_csrf_token": token, "server": a.name,
            "mission": "Foothold Afghanistan v6.7.2.miz",
            "config_revision": seam.revision,
            "defaults_revision": _hidden(page.text, "defaults_revision"),
            "restore_value": era,
        })
    assert reply.status_code == 303
    assert len(seam.writes) == 1
    text = seam.writes[0][2]
    assert 'Era = "Vietnam"' in text
    assert "PvP = false" in text and "StartNormal = true" in text


@pytest.mark.asyncio
async def test_restore_route_refuses_stale_source_empty_selection_and_stale_config(
        config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    seam.text = _RESTORE_NOW
    seam.defaults_text = _RESTORE_NOW.replace('"Modern"', '"Vietnam"')
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.RESTORE_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        choices = _restore_choices(page.text)
        era = next(value for label, value in choices.items() if label.endswith("Era"))
        token = token_of(page.text)
        base = {"_csrf_token": token, "server": a.name,
                "mission": "Foothold Afghanistan v6.7.2.miz",
                "config_revision": seam.revision,
                "defaults_revision": _hidden(page.text, "defaults_revision")}

        stale_source = await http.post(foothold_page.RESTORE_PATH,
                                       data={**base, "defaults_revision": "0" * 64,
                                             "restore_value": era})
        assert stale_source.status_code == 303
        assert seam.writes == []
        after = await http.get(stale_source.headers["location"])
        assert foothold_page.RESTORE_STALE_SOURCE in html.unescape(after.text)

        empty = await http.post(foothold_page.RESTORE_PATH, data=base)
        assert empty.status_code == 303 and seam.writes == []
        after = await http.get(empty.headers["location"])
        assert foothold_page.RESTORE_SELECT in html.unescape(after.text)

        stale_config = await http.post(foothold_page.RESTORE_PATH,
                                       data={**base, "config_revision": "0" * 64,
                                             "restore_value": era})
        assert stale_config.status_code == 303 and seam.writes == []
        after = await http.get(stale_config.headers["location"])
        assert foothold_page.STALE_CONFIG in html.unescape(after.text)


@pytest.mark.asyncio
async def test_presets_route_saves_applies_removes_and_refuses_stale_revisions(
        config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    seam.text = SYNTHETIC
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.PRESETS_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        assert page.status_code == 200, page.text[:500]
        assert foothold_page.PRESET_EMPTY in html.unescape(page.text)
        token = token_of(page.text)
        base = {"_csrf_token": token, "server": a.name,
                "mission": "Foothold Afghanistan v6.7.2.miz",
                "config_revision": seam.revision}

        saved = await http.post(foothold_page.PRESETS_PATH,
                                data={**base, "preset_action": "save",
                                      "preset_name": "Mine"})
        assert saved.status_code == 303
        assert seam.presets == {"Mine": SYNTHETIC}

        stale_save = await http.post(foothold_page.PRESETS_PATH,
                                     data={**base, "config_revision": "0" * 64,
                                           "preset_action": "save", "preset_name": "Second"})
        assert stale_save.status_code == 303
        assert set(seam.presets) == {"Mine"}
        after = await http.get(stale_save.headers["location"])
        assert foothold_page.STALE_CONFIG in html.unescape(after.text)

        page = await http.get(foothold_page.PRESETS_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        body = html.unescape(page.text)
        assert "Mine" in body and foothold_page.PRESET_APPLY in body
        preset_revision = _hidden(page.text, "preset_revision")

        stale_apply = await http.post(foothold_page.PRESETS_PATH,
                                      data={**base, "preset_action": "apply",
                                            "preset_name": "Mine",
                                            "preset_revision": "0" * 64})
        assert stale_apply.status_code == 303 and seam.writes == []
        after = await http.get(stale_apply.headers["location"])
        assert foothold_page.PRESET_CHANGED in html.unescape(after.text)

        stale_remove = await http.post(foothold_page.PRESETS_PATH,
                                       data={**base, "preset_action": "remove",
                                             "preset_name": "Mine",
                                             "preset_revision": "0" * 64})
        assert stale_remove.status_code == 303
        assert "Mine" in seam.presets

        replacement = SYNTHETIC.replace("PvP = false", "PvP = true")
        seam.presets["Mine"] = replacement
        preset_revision = hashlib.sha256(replacement.encode("utf-8")).hexdigest()
        applied = await http.post(foothold_page.PRESETS_PATH,
                                  data={**base, "preset_action": "apply",
                                        "preset_name": "Mine",
                                        "preset_revision": preset_revision})
        assert applied.status_code == 303
        assert len(seam.writes) == 1 and seam.writes[0][2] == replacement

        confirm = await http.get(foothold_page.PRESETS_PATH
                                 + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz"
                                 + "&remove=Mine")
        assert foothold_page.PRESET_CONFIRM in html.unescape(confirm.text)
        removed = await http.post(foothold_page.PRESETS_PATH,
                                  data={"_csrf_token": token_of(confirm.text),
                                        "server": a.name,
                                        "mission": "Foothold Afghanistan v6.7.2.miz",
                                        "config_revision": seam.revision,
                                        "preset_action": "remove", "preset_name": "Mine",
                                        "preset_revision": preset_revision})
        assert removed.status_code == 303
        assert seam.presets == {}

        base["config_revision"] = seam.revision
        for name in ("One", "Two", "Three"):
            reply = await http.post(foothold_page.PRESETS_PATH,
                                    data={**base, "preset_action": "save",
                                          "preset_name": name})
            assert reply.status_code == 303
        overflow = await http.post(foothold_page.PRESETS_PATH,
                                   data={**base, "preset_action": "save",
                                         "preset_name": "Four"})
        assert overflow.status_code == 303
        assert set(seam.presets) == {"One", "Two", "Three"}
        after = await http.get(overflow.headers["location"])
        assert "three presets" in html.unescape(after.text)


@pytest.mark.asyncio
async def test_import_route_reviews_then_applies_and_refuses_stale_source(
        config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    seam.text = SYNTHETIC
    seam.defaults_text = SYNTHETIC.replace("PvP = false", "PvP = true")
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    stub_identity({"Admin"})
    source_revision = hashlib.sha256(seam.defaults_text.encode("utf-8")).hexdigest()
    target = json.dumps([a.name, seam.revision])
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.IMPORT_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        assert page.status_code == 200, page.text[:500]
        token = token_of(page.text)
        base = {"_csrf_token": token, "server": a.name,
                "mission": "Foothold Afghanistan v6.7.2.miz",
                "import_mode": "replace", "source_revision": source_revision,
                "import_target": target}

        stale = await http.post(foothold_page.IMPORT_PATH,
                                data={**base, "import_action": "review",
                                      "source_revision": "0" * 64})
        assert stale.status_code == 303 and seam.writes == []
        after = await http.get(stale.headers["location"])
        assert foothold_page.IMPORT_STALE_SOURCE in html.unescape(after.text)

        missing = await http.post(foothold_page.IMPORT_PATH,
                                  data={**base, "import_action": "review",
                                        "import_target": ""})
        assert missing.status_code == 303 and seam.writes == []
        after = await http.get(missing.headers["location"])
        assert foothold_page.IMPORT_SELECT in html.unescape(after.text)

        review = await http.post(foothold_page.IMPORT_PATH,
                                 data={**base, "import_action": "review"})
        assert review.status_code == 200, review.text[:500]
        assert seam.writes == []
        assert foothold_page.IMPORT_READY in html.unescape(review.text) or \
            foothold_page.IMPORT_STALE not in html.unescape(review.text)

        applied = await http.post(foothold_page.IMPORT_PATH,
                                  data={**base, "import_action": "apply"})
        assert applied.status_code == 303
        assert len(seam.writes) == 1
        assert seam.writes[0][0] == a.name
        assert "PvP = true" in seam.writes[0][2]


@pytest.mark.asyncio
async def test_import_route_refuses_out_of_scope_target(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    seam.text = SYNTHETIC
    seam.defaults_text = SYNTHETIC
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        page = await http.get(foothold_page.IMPORT_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        token = token_of(page.text)
        reply = await http.post(foothold_page.IMPORT_PATH, data={
            "_csrf_token": token, "server": a.name,
            "mission": "Foothold Afghanistan v6.7.2.miz",
            "import_mode": "replace",
            "source_revision": hashlib.sha256(seam.defaults_text.encode()).hexdigest(),
            "import_target": json.dumps([b.name, None]),
            "import_action": "review",
        })
    assert reply.status_code == 404
    assert seam.writes == []


@pytest.mark.asyncio
async def test_updates_route_review_writes_nothing_and_refuses_unreviewed_apply(
        config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    release = foothold_page.releases.Release("v2.0.0", {})

    async def fake_latest():
        return release

    monkeypatch.setattr(foothold_page.releases, "latest", fake_latest)
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.UPDATES_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        assert page.status_code == 200, page.text[:500]
        assert seam.writes == []
        editor = await http.get(foothold_page.EDITOR_PATH
                                + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        token = token_of(editor.text)
        reply = await http.post(foothold_page.UPDATES_PATH, data={
            "_csrf_token": token, "server": a.name,
            "mission": "Foothold Afghanistan v6.7.2.miz",
            "release_tag": "v2.0.0", "update_action": "mission",
            "mission_asset": "Foothold_Afghanistan_v2.0.0.zip",
            "review_revision": "not-reviewed",
        })
        assert reply.status_code == 303
        assert seam.writes == []
        after = await http.get(reply.headers["location"])
        assert foothold_page.UPDATES_CONFIRM in html.unescape(after.text)


@pytest.mark.asyncio
async def test_table_editors_keep_their_cell_controls(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(
            foothold_page.EDITOR_PATH
            + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
    assert page.status_code == 200, page.text[:600]
    body = html.unescape(page.text)

    rows = re.findall(r'<tr data-row-index="\d+"[^>]*>.*?</tr>',
                      _table_for(body, "RedTemplateEnabled"), re.S)
    assert len(rows) == 2
    for row in rows:
        assert row.count('type="checkbox"') == 1
        assert 'name="t.RedTemplateEnabled.' in row
        assert 'name="rm.' not in row

    field = _table_for(body, "TankerRadioSettings")
    assert 'name="tf.TankerRadioSettings.1.frequencyMHz"' in field
    assert 'name="tf.TankerRadioSettings.1.tacanChannel"' in field
    value = _table_for(body, "WarehouseLimits")
    assert 'name="tv.WarehouseLimits.1" value="100"' in value
    assert 'name="tv.WarehouseLimits.2" value="50"' in value


# ── upload route mechanics, restore guard and worker-thread save ────────────

class _UploadAction:
    key = "mission_upload"
    capability = "missions.upload"
    qualname = "upload_mission"


def _allow_upload(monkeypatch):
    monkeypatch.setattr(foothold_page, "_mission_action",
                        lambda request, key: _UploadAction() if key == "mission_upload" else None)


async def _editor_token(http, server):
    page = await http.get(foothold_page.EDITOR_PATH
                          + f"?server={server.name}&mission=Foothold Afghanistan v6.7.2.miz")
    assert page.status_code == 200, page.text[:400]
    return token_of(page.text)


async def _inspect_upload(http, server, token, name="Good.miz", payload=b"MIZ-BYTES"):
    return await http.post(
        foothold_page.UPLOAD_PATH,
        data={"_csrf_token": token, "server": server.name, "upload_action": "inspect",
              "upload_id": "", "download_name": name},
        files={"file": (name, payload, "application/octet-stream")})


async def _upload_step(http, server, token, upload_id, action, *, name="Good.miz", **extra):
    data = {"_csrf_token": token, "server": server.name, "upload_action": action,
            "upload_id": upload_id, "download_name": name}
    data.update(extra)
    return await http.post(foothold_page.UPLOAD_PATH, data=data)


@pytest.mark.asyncio
async def test_upload_cancel_and_eviction_drop_the_pending_review(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    _allow_upload(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a])
    async with asgi_client(app) as http:
        await sign_in(http, "specialk")
        token = await _editor_token(http, a)
        page = await _inspect_upload(http, a, token)
        assert page.status_code == 200, page.text[:400]
        upload_id = _hidden(page.text, "upload_id")
        cancel = await _upload_step(http, a, token, upload_id, "cancel")
        assert cancel.status_code == 303
        confirm = await _upload_step(http, a, token, upload_id, "confirm", update_config="1")
        assert confirm.status_code == 303
        after = html.unescape((await http.get(confirm.headers["location"])).text)
        assert "This upload review expired" in after
        assert seam.install_calls == []

        monkeypatch.setattr(foothold_page, "REVIEW_SECONDS", 0.05)
        page = await _inspect_upload(http, a, token)
        assert page.status_code == 200
        upload_id = _hidden(page.text, "upload_id")
        await asyncio.sleep(0.15)
        expired = await _upload_step(http, a, token, upload_id, "confirm", update_config="1")
        assert expired.status_code == 303
        after = html.unescape((await http.get(expired.headers["location"])).text)
        assert "This upload review expired" in after
        assert seam.install_calls == []


@pytest.mark.asyncio
async def test_upload_confirmation_binds_the_load_choice(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    server, _ = _cluster()
    seam.missions_by_server[server.name] = [_mission()]
    _enable_load(server, monkeypatch)
    server.players[2] = object()
    async with asgi_client(_app(config_dir, [server])) as http:
        await sign_in(http, "specialk")
        token = await _editor_token(http, server)
        page = await _inspect_upload(http, server, token)
        assert "People are flying!" in page.text
        token_id = _hidden(page.text, "upload_id")
        options = dict(update_config="1", add_rotation="1", load="1", load_choice="later", modify_mission="0")
        review = await _upload_step(http, server, token, token_id, "mission", **options)
        assert _hidden(review.text, "load_choice") == "later" and _hidden(review.text, "modify_mission") == "0"
        for change in (dict(load_choice="yes"), dict(modify_mission="1")):
            await _upload_step(http, server, token, token_id, "confirm", **(options | change))
            assert not seam.installs
        await _upload_step(http, server, token, token_id, "confirm", **options)
        assert server.on_empty == dict(method="load", mission_id=2, run_extensions=False, use_orig=True)
        server.loadMission.assert_not_awaited()


@pytest.mark.asyncio
async def test_upload_confirm_requires_the_reviewed_target(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    _allow_upload(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a])
    async with asgi_client(app) as http:
        await sign_in(http, "specialk")
        token = await _editor_token(http, a)
        page = await _inspect_upload(http, a, token)
        assert page.status_code == 200, page.text[:400]
        assert re.search(r'type="checkbox" name="update_config"[^>]*checked', page.text)
        upload_id = _hidden(page.text, "upload_id")
        early = await _upload_step(http, a, token, upload_id, "confirm", update_config="1")
        assert early.status_code == 303
        body = html.unescape((await http.get(early.headers["location"])).text)
        assert "Review the Config changes before confirming the upload." in body
        assert seam.install_calls == []

        review = await _upload_step(http, a, token, upload_id, "mission",
                                    name="Good", update_config="1")
        assert review.status_code == 200, review.text[:400]
        wrong = await _upload_step(http, a, token, upload_id, "confirm",
                                   name="Other", update_config="1")
        assert wrong.status_code == 303
        body = html.unescape((await http.get(wrong.headers["location"])).text)
        assert "Review the Config changes before confirming the upload." in body
        assert seam.install_calls == []

        good = await _upload_step(http, a, token, upload_id, "confirm",
                                  name="Good", update_config="1")
        assert good.status_code == 303
        assert len(seam.install_calls) == 1
        assert seam.install_calls[0][:3] == (a.name, "Good.miz", True)
        assert len(seam.recorded_uploads) == 1


@pytest.mark.asyncio
async def test_upload_review_cap_holds_at_three(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    _allow_upload(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a])
    clients = []
    try:
        statuses = []
        for index in range(4):
            http = asgi_client(app)
            await http.__aenter__()
            clients.append(http)
            await sign_in(http, "specialk")
            token = await _editor_token(http, a)
            reply = await _inspect_upload(http, a, token, name=f"Mission{index}.miz",
                                          payload=f"MIZ-{index}".encode())
            statuses.append(reply.status_code)
            if index == 3:
                body = html.unescape((await http.get(reply.headers["location"])).text)
                assert "Three mission reviews are open" in body
        assert statuses == [200, 200, 200, 303]
    finally:
        for http in clients:
            await http.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_upload_double_submit_claims_once_and_rejects_the_second(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    _allow_upload(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a])
    async with asgi_client(app) as http:
        await sign_in(http, "specialk")
        token = await _editor_token(http, a)
        page = await _inspect_upload(http, a, token)
        upload_id = _hidden(page.text, "upload_id")
        review = await _upload_step(http, a, token, upload_id, "mission",
                                    name="Good", update_config="1")
        assert review.status_code == 200, review.text[:400]
        real_read = seam.read_saves

        async def slow_read(server, mission):
            await asyncio.sleep(0.05)
            return await real_read(server, mission)

        monkeypatch.setattr(foothold_page.missions, "read_saves", slow_read)
        async with asgi_client(app) as second_client:
            second_client.cookies.update(http.cookies)
            form = {"_csrf_token": token, "server": a.name, "upload_action": "confirm",
                    "upload_id": upload_id, "download_name": "Good", "update_config": "1"}
            first, second = await asyncio.gather(
                http.post(foothold_page.UPLOAD_PATH, data=form),
                second_client.post(foothold_page.UPLOAD_PATH, data=form))
            assert first.status_code == second.status_code == 303
            assert len(seam.install_calls) == 1
            bodies = [html.unescape((await http.get(first.headers["location"])).text),
                      html.unescape((await second_client.get(second.headers["location"])).text)]
        assert any(foothold_page.UPDATES_CONFIRM in body for body in bodies)


@pytest.mark.asyncio
async def test_upload_reinspect_cancels_the_old_eviction_timer(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    _allow_upload(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a])
    async with asgi_client(app) as http:
        await sign_in(http, "specialk")
        token = await _editor_token(http, a)
        monkeypatch.setattr(foothold_page, "REVIEW_SECONDS", 0.05)
        first = await _inspect_upload(http, a, token)
        assert first.status_code == 200
        upload_id = _hidden(first.text, "upload_id")
        monkeypatch.setattr(foothold_page, "REVIEW_SECONDS", 10)
        second = await _inspect_upload(http, a, token)
        assert second.status_code == 200
        assert _hidden(second.text, "upload_id") == upload_id
        await asyncio.sleep(0.15)
        fresh = await _upload_step(http, a, token, upload_id, "mission",
                                   name="Good", update_config="1")
        assert fresh.status_code == 200, fresh.text[:400]
        assert "Review Config changes" in fresh.text


@pytest.mark.asyncio
async def test_upload_review_and_notice_render_relative_paths(config_dir, monkeypatch, tmp_path):
    seam = Seam().install(monkeypatch)
    _allow_upload(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    base = f"{tmp_path}/DCS/Missions"

    async def missions_dir():
        return base

    monkeypatch.setattr(a, "get_missions_dir", missions_dir)
    seam.targets[a.name] = f"{base}/Saves/Foothold Config.lua"
    app = _app(config_dir, [a])
    async with asgi_client(app) as http:
        await sign_in(http, "specialk")
        token = await _editor_token(http, a)
        page = await _inspect_upload(http, a, token)
        assert page.status_code == 200, page.text[:400]
        assert str(tmp_path) not in html.unescape(page.text)
        upload_id = _hidden(page.text, "upload_id")
        review = await _upload_step(http, a, token, upload_id, "mission",
                                    name="Good", update_config="1")
        assert review.status_code == 200, review.text[:400]
        body = html.unescape(review.text)
        assert str(tmp_path) not in body
        assert "Missions/Saves/Foothold Config.lua" in body
        confirm = await _upload_step(http, a, token, upload_id, "confirm",
                                     name="Good", update_config="1")
        assert confirm.status_code == 303
        after = html.unescape((await http.get(confirm.headers["location"])).text)
        assert str(tmp_path) not in after
        assert "Missions/Saves/Foothold Config.lua" in after


@pytest.mark.asyncio
async def test_installation_notice_paths_are_relative(monkeypatch):
    recorded = []
    monkeypatch.setattr(foothold_page, "_notice",
                        lambda request, message, ok=False: recorded.append(message))
    monkeypatch.setattr(foothold_page.i18n, "translate", lambda request, message: message)
    result = WriteResult(ok=True, path="/srv/node/Missions/Good.miz", status="ok")
    config = WriteResult(ok=True, path="/srv/node/Missions/Saves/Foothold Config.lua",
                         status="ok")
    await foothold_page._installation_notice(None, result, config, None, upload=True)
    assert "/srv/node" not in recorded[0]
    assert "Missions/Saves/Foothold Config.lua" in recorded[0]
    assert ".bak" not in recorded[0] and "updated" in recorded[0]


_RESTORE_GUARD_HEAD = (
    "-- ============================================================================\n"
    "-- Mission options\n"
    "-- ============================================================================\n\n"
)
_RESTORE_GUARD_CURRENT = _RESTORE_GUARD_HEAD + (
    "PvP = true\n\n"
    '-- @gui label="Funds" visibleWhen="PvP:true"\n'
    "Funds = 100\n"
)
_RESTORE_GUARD_SOURCE = _RESTORE_GUARD_HEAD + "PvP = false\nFunds = 200\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["single", "multi", "permission", "stale", "single_miz", "multi_miz"])
async def test_template_keeps_instance_settings_and_compares_only_one_target(config_dir, monkeypatch, case):
    from unittest.mock import AsyncMock, Mock

    _allow_upload(monkeypatch)
    miz = case.endswith("_miz")
    multi = case.startswith("multi")
    servers = _cluster()[:2 if multi else 1]
    compare = Mock(wraps=foothold_page._mission_differences)
    monkeypatch.setattr(foothold_page, "_mission_differences", compare)
    defaults = _RESTORE_GUARD_HEAD + """Era = "Modern"
FootholdLocale = "EN"
EnableWingMan = false
-- @gui label="Wingman player limit" disabledWhen="EnableWingMan:false"
WingManMaxPlayers = 1
"""
    incoming = defaults + "NewSetting = true\n"
    targets, saved = [], {}
    for server, era in zip(servers, ("Coldwar", "Modern")):
        old = defaults.replace("Modern", era).replace("Players = 1", "Players = 5")
        server.node.read_file = AsyncMock(return_value=old.encode())
        targets.append(json.dumps([server.name, hashlib.sha256(old.encode()).hexdigest()]))

    async def write(node, path, data, **kwargs):
        saved[node.name, path] = data.decode()
        return "OK"

    monkeypatch.setattr(missions, "_write_bytes", write)
    path = foothold_page.IMPORT_PATH
    async with asgi_client(_app(config_dir, servers)) as http:
        await sign_in(http, "specialk")
        params = dict(server=servers[0].name, config="Normal")
        page = await http.get(path, params=dict(params, source="miz") if miz else params)
        form = dict(params, _csrf_token=token_of(page.text), import_target=targets)
        if miz:
            plan = types.SimpleNamespace(name="Mission.miz", entry="l10n/DEFAULT/Foothold Config.lua",
                                         defaults=incoming, revision="a" * 64)
            monkeypatch.setattr(foothold_page, "_inspect_mission_file", AsyncMock(return_value=(plan, None)))
            form.update(source="local_miz", import_mode="keep")
            files = {"file": ("Mission.miz", b"MIZ")}
        else:
            assert _hidden(page.text, "import_mode") == "template"
            form.update(import_mode="template")
            files = {"config_file": ("Foothold Config.lua", incoming.encode())}
        review = await http.post(path, data=dict(form, import_action="review"), files=files)
        assert review.status_code == 200 and not saved
        assert 'name="file_data"' not in review.text
        assert compare.call_count == (0 if multi else 1)
        assert ('class="mono fh-proposed"' in review.text) == (not multi)
        if multi:
            assert "Apply to 2 instances" in review.text
        if case == "permission":
            monkeypatch.setattr(foothold_page, "_mission_action", lambda request, key: None)
        if case == "stale":
            servers[0].node.read_file.return_value = b"-- changed"
        reply = await http.post(path, data=dict(form, import_action="apply",
                                                source_revision=_hidden(review.text, "source_revision")))
        if case == "permission":
            assert reply.status_code == 403 and not saved
            return
        if case == "stale":
            assert "Failed Config updates" in reply.text and not saved
            return
        assert reply.status_code == (200 if multi else 303)
        assert compare.call_count == (0 if multi else 1)
        for server, era in zip(servers, ("Coldwar", "Modern")):
            files = {path: data for (node, path), data in saved.items() if node == server.node.name}
            config = next(path for path in files if path.endswith(".lua"))
            assert files[config] == incoming.replace("Modern", era).replace("Players = 1", "Players = 5")
            assert "NewSetting" in files[config + ".new.json"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["single", "multi", "limit_only", "forged", "stale"])
async def test_file_import_keeps_newly_locked_settings_and_reports_failures(config_dir, monkeypatch, case):
    from unittest.mock import AsyncMock

    text = _RESTORE_GUARD_HEAD + """Era = "Coldwar"
FootholdLocale = "EN"
EnableWingMan = true
-- @gui label="Wingman player limit" disabledWhen="EnableWingMan:false"
WingManMaxPlayers = 2
-- @gui label="Wingman cost" disabledWhen="EnableWingMan:false"
WingManCost = 25
Extra = 3
"""
    incoming = (text.replace("= true", "= false").replace("Players = 2", "Players = 1")
                .replace("Cost = 25", "Cost = 10").replace("Extra = 3", "Extra = 4"))
    servers = _cluster()[:2 if case in ("multi", "stale") else 1]
    if case == "multi":
        incoming = incoming.replace("Coldwar", "Modern")
    revision = hashlib.sha256(text.encode()).hexdigest()
    targets = [json.dumps([server.name, revision]) for server in servers]
    saved = {}
    for server in servers:
        server.node.read_file = AsyncMock(return_value=text.encode())

    async def write(node, path, data, **kwargs):
        saved[path] = data.decode()
        return "OK"

    monkeypatch.setattr(missions, "_write_bytes", write)
    path = foothold_page.IMPORT_PATH
    async with asgi_client(_app(config_dir, servers)) as http:
        await sign_in(http, "specialk")
        params = dict(server=servers[0].name, config="Normal")
        page = await http.get(path, params=params)
        form = dict(params, _csrf_token=token_of(page.text), source_revision=revision, import_mode="file",
                    import_target=targets)
        review = await http.post(path, data=dict(form, import_action="review"),
                                 files={"config_file": ("Foothold Config.lua", incoming.encode())})
        assert review.status_code == 200 and not saved
        assert review.text.count("Wingman player limit, Wingman cost") == len(servers)
        if case == "multi":
            assert review.text.count("Coldwar → Modern") == 2
        apply = dict(form, import_action="apply", file_name=_hidden(review.text, "file_name"),
                     file_data=_hidden(review.text, "file_data"))
        if case == "stale":
            servers[1].node.read_file.return_value = (text + "-- edited\n").encode()
        if len(servers) == 1:
            choices = re.findall(r'name="value.0" value="(\d+)"', review.text)
            assert len(choices) == 4
            apply["value.0"] = (["-1"] if case == "forged" else
                                [str(text.index("2\n"))] if case == "limit_only" else choices)
        reply = await http.post(path, data=apply)
        if case in ("forged", "stale"):
            assert reply.status_code == 200 and 'class="notice bad" role="alert"' in reply.text
            assert 'class="fh-error"' in reply.text and "Failed Config updates" in reply.text
            assert not any(servers[-1].node.name in p for p in saved)
            if case == "forged":
                assert not saved
                return
        elif case == "multi":
            assert reply.status_code == 200 and reply.text.count("Skipped hidden or locked settings") == 2
        else:
            assert reply.status_code == 303
            editor = await http.get(reply.headers["location"])
            assert ("Skipped hidden or locked settings" in editor.text) == (case == "single")
        outputs = [v for k, v in saved.items() if k.endswith(".lua")]
        assert len(outputs) == (2 if case == "multi" else 1)
        for output in outputs:
            if case == "limit_only":
                assert output == text.replace("Players = 2", "Players = 1")
            else:
                expected = text.replace("= true", "= false").replace("Extra = 3", "Extra = 4")
                assert output == (expected.replace("Coldwar", "Modern") if case == "multi" else expected)


@pytest.mark.asyncio
async def test_restore_route_refuses_a_crafted_choice_that_becomes_hidden(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    seam.text = _RESTORE_GUARD_CURRENT
    seam.defaults_text = _RESTORE_GUARD_SOURCE
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.RESTORE_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        assert page.status_code == 200, page.text[:400]
        choices = _restore_choices(page.text)
        assert len(choices) == 2
        token = token_of(page.text)
        reply = await http.post(foothold_page.RESTORE_PATH, data={
            "_csrf_token": token, "server": a.name,
            "mission": "Foothold Afghanistan v6.7.2.miz",
            "config_revision": seam.revision,
            "defaults_revision": _hidden(page.text, "defaults_revision"),
            "restore_value": list(choices.values()),
        })
        assert reply.status_code == 303
        assert seam.writes == []
        after = html.unescape((await http.get(reply.headers["location"])).text)
        assert "would be hidden or locked" in after


_BOUNDED = _RESTORE_GUARD_HEAD + (
    '-- @gui label="Radios" min="10" max="60"\n'
    "Radios = {\n"
    '    ["One"] = 20,\n'
    "}\n\n"
    '-- @gui label="Fields" editor="fieldTable" fields="freq:Frequency:number" min="1" max="5"\n'
    "Fields = {\n"
    '    ["Row"] = { freq = 2 },\n'
    "}\n"
)


@pytest.mark.asyncio
async def test_saving_an_out_of_range_added_row_is_refused_and_writes_nothing(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    seam.text = _BOUNDED
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.EDITOR_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        assert page.status_code == 200, page.text[:400]
        token = token_of(page.text)
        base = {"_csrf_token": token, "config_revision": seam.revision, "server": a.name,
                "mission": "Foothold Afghanistan v6.7.2.miz"}
        for extra in ({"add.Radios.key": "Two", "add.Radios.value": "999"},
                      {"add.Fields.key": "Row2", "add.Fields.freq": "9"}):
            reply = await http.post(foothold_page.SAVE_PATH, data={**base, **extra})
            assert reply.status_code == 303
            after = html.unescape((await http.get(reply.headers["location"])).text)
            assert "is above the maximum" in after
            assert seam.writes == []
        good = await http.post(foothold_page.SAVE_PATH,
                               data={**base, "add.Radios.key": "Two", "add.Radios.value": "30"})
        assert good.status_code == 303
        assert len(seam.writes) == 1
        assert '["Two"] = 30' in seam.writes[0][2]


@pytest.mark.asyncio
async def test_the_save_path_applies_the_posted_form_in_a_worker_thread(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a])
    calls = []
    original = foothold_page._apply_posted_form

    def recording(*args, **kwargs):
        calls.append(threading.current_thread())
        return original(*args, **kwargs)

    monkeypatch.setattr(foothold_page, "_apply_posted_form", recording)
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        page = await http.get(foothold_page.EDITOR_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        token = token_of(page.text)
        reply = await http.post(foothold_page.SAVE_PATH, data={
            "_csrf_token": token, "config_revision": seam.revision, "server": a.name,
            "mission": "Foothold Afghanistan v6.7.2.miz", "f.Era": '"Vietnam"'})
        assert reply.status_code == 303
    assert len(calls) == 1
    assert calls[0] is not threading.main_thread()
    assert len(seam.writes) == 1


def _foothold_miz(tmp_path):
    path = tmp_path / "built.miz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("l10n/DEFAULT/Foothold Config.lua", (
            "-- Foothold release: v6.7.2\n"
            "-- Foothold mission version: v6.7.2\n"
            "-- Foothold map: Afghanistan\n\n"
            "PvP = false\n").encode("utf-8"))
        archive.writestr("mission", b"mission = {\n}\n")
    return path.read_bytes()


class _SavesProbeNode(FakeNode):
    def __init__(self, name, missions_dir, miz_path, miz_bytes, saves_dir, saves_error):
        super().__init__(name)
        self.missions_dir = missions_dir.rstrip("/")
        self.miz_path = miz_path
        self.miz_bytes = miz_bytes
        self.saves_dir = saves_dir.rstrip("/")
        self.saves_error = saves_error

    async def read_file(self, path):
        if path == self.miz_path:
            return self.miz_bytes
        raise FileNotFoundError(path)

    async def list_directory(self, path, *, pattern=None, traverse=False, ignore=None):
        base = path.rstrip("/")
        if base == self.saves_dir:
            raise self.saves_error()
        if base == self.missions_dir:
            return path, [self.miz_path]
        return path, []


@pytest.mark.asyncio
async def test_a_saves_probe_node_failure_renders_the_error_state(config_dir, tmp_path):
    missions.clear_cache()
    a, b = _cluster()
    missions_dir = f"/{a.node.name}/{a.instance.name}/Missions"
    miz_path = f"{missions_dir}/Foothold Afghanistan v6.7.2.miz"
    a.node = _SavesProbeNode(a.node.name, missions_dir, miz_path, _foothold_miz(tmp_path),
                             f"{missions_dir}/Saves", lambda: OSError("node unreachable"))
    app = _app(config_dir, [a])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.PICKER_PATH + "?manage=1")
    assert page.status_code == 200, page.text[:400]
    body = html.unescape(page.text)
    assert foothold_page.MISSION_LIST_FAILED in body
    assert foothold_page.NO_MISSIONS not in body
    assert foothold_page.NOT_CREATED not in body
    assert "Create Config" not in body


@pytest.mark.asyncio
async def test_a_missing_saves_directory_stays_absent_in_the_picker(config_dir, tmp_path):
    missions.clear_cache()
    a, b = _cluster()
    missions_dir = f"/{a.node.name}/{a.instance.name}/Missions"
    miz_path = f"{missions_dir}/Foothold Afghanistan v6.7.2.miz"
    a.node = _SavesProbeNode(a.node.name, missions_dir, miz_path, _foothold_miz(tmp_path),
                             f"{missions_dir}/Saves", lambda: FileNotFoundError("no saves"))
    app = _app(config_dir, [a])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.PICKER_PATH + "?manage=1")
    assert page.status_code == 200, page.text[:400]
    body = html.unescape(page.text)
    assert "Foothold Afghanistan v6.7.2.miz" in body
    assert "Create Config" in body
    assert foothold_page.MISSION_LIST_FAILED not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["empty", "now", "later", "join", "leave", "pending", "replace", "no_scheduler", "retry"])
async def test_download_load_uses_mission_actions(config_dir, monkeypatch, case):
    seam = Seam().install(monkeypatch)
    server, _ = _cluster()
    scheduler = _enable_load(server, monkeypatch)
    if case == "no_scheduler":
        monkeypatch.setattr(foothold_page, "_scheduler", lambda: None)
    if case not in ("empty", "join"):
        server.players[2] = object()
    if case in ("pending", "replace"):
        server.on_empty = {"method": "shutdown"}
    mission = _mission()
    seam.missions_by_server[server.name] = [mission]
    plan, _ = await seam.review_upload(server, "New.miz", b"MIZ")
    release = foothold_page.releases.Release("v2.0.0", {})
    monkeypatch.setattr(foothold_page.releases, "latest", AsyncMock(return_value=release))
    monkeypatch.setattr(foothold_page, "_review_package",
                        AsyncMock(return_value=(types.SimpleNamespace(name="New.zip"), plan)))
    async with asgi_client(_app(config_dir, [server])) as http:
        await sign_in(http, "specialk")
        form = dict(_csrf_token=await _editor_token(http, server), server=server.name,
                    mission=mission.relative_path, release_tag=release.tag, mission_asset="New.zip")
        page = await http.post(foothold_page.UPDATES_PATH, data=dict(form, update_action="review"))
        assert page.status_code == 200 and 'data-load-choices' in page.text
        assert ("People are flying!" in page.text) == server.is_populated()
        assert re.search(r'name="modify_mission" value="1"[^>]+checked', page.text)
        if case == "no_scheduler":
            assert "Load when empty" not in page.text
        if case == "retry":
            conflict = WriteResult(ok=False, path=plan.name, status="already_present")
            monkeypatch.setattr(missions, "install_download", AsyncMock(return_value=(conflict, None)))
            page = await http.post(foothold_page.UPDATES_PATH, data=dict(
                form, update_action="mission", review_revision=plan.revision, download_name=plan.name,
                add_rotation="1", load="1", load_choice="later", modify_mission="0"))
            assert page.status_code == 200 and re.search(r'name="load_choice" value="later"[^>]+checked', page.text)
            assert not re.search(r'name="modify_mission" value="1"[^>]+checked', page.text)
            server.loadMission.assert_not_awaited()
            return
        if case in ("now", "pending", "replace", "no_scheduler"):
            form.update(load_choice="yes")
        if case == "replace":
            assert 'name="replace_pending"' in page.text
            form.update(replace_pending="1")
        if case in ("later", "leave"):
            form.update(load_choice="later")
        if case == "leave":
            server.players.clear()
        if case == "join":
            server.players[3] = object()
        page = await http.post(foothold_page.UPDATES_PATH, data=dict(
            form, update_action="mission", review_revision=plan.revision, download_name=plan.name,
            add_rotation="1", load="1", update_config="1"))
        assert page.status_code == 303 and len(seam.installs) == 1
        if case in ("join", "pending"):
            server.loadMission.assert_not_awaited()
            assert server.on_empty == ({"method": "shutdown"} if case == "pending" else {})
            return
        if case == "later":
            server.loadMission.assert_not_awaited()
            server.setStartIndex.assert_awaited_once_with(2)
            server.players.clear()
            await scheduler.run_action(server, server.on_empty)
        elif case in ("replace", "leave"):
            assert not server.on_empty
        server.loadMission.assert_awaited_once()
        assert server.loadMission.await_args.kwargs["modify_mission"] is True
        assert server.loadMission.await_args.kwargs["use_orig"] is True


async def _full_review(config_dir, monkeypatch, check):
    seam = Seam().install(monkeypatch)
    server, _ = _cluster()
    _enable_load(server, monkeypatch)
    mission = _mission()
    seam.missions_by_server[server.name] = [mission]
    plan, _ = await seam.review_upload(server, "New.miz", b"MIZ")
    release = foothold_page.releases.Release("v2.0.0", {})
    monkeypatch.setattr(foothold_page.releases, "latest", AsyncMock(return_value=release))
    monkeypatch.setattr(foothold_page, "_review_package",
                        AsyncMock(return_value=(types.SimpleNamespace(name="New.zip"), plan)))
    async with asgi_client(_app(config_dir, [server])) as http:
        await sign_in(http, "specialk")
        form = dict(_csrf_token=await _editor_token(http, server), server=server.name,
                    mission=mission.relative_path, release_tag=release.tag, mission_asset="New.zip")
        page = await http.post(foothold_page.UPDATES_PATH, data=dict(form, update_action="review"))
        assert page.status_code == 200
        form.update(update_action="mission", review_revision=plan.revision, download_name=plan.name)
        return await check(http, server, seam, form, page.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "keep", "stale"])
async def test_download_warehouse_review_and_commit(config_dir, monkeypatch, mode):
    from dataclasses import replace

    async def check(http, server, seam, form, markup):
        source = "stamp:Old.miz"
        choices = AsyncMock(return_value=[dict(name="Old.miz", value=source)])
        plan = foothold_page._review_package.return_value[1]
        apply = AsyncMock(return_value=replace(plan, data=b"preserved"))
        install = AsyncMock(wraps=seam.install_download)
        monkeypatch.setattr(foothold_page.missionwarehouse, "choices", choices)
        monkeypatch.setattr(foothold_page.missionwarehouse, "apply", apply)
        monkeypatch.setattr(missions, "install_download", install)
        form.update(warehouse_source=source, update_config="1")
        if mode != "default":
            profile = dict(form, task="warehouses")
            stale = await http.post(foothold_page.PROFILES_PATH, data=dict(profile, review_revision="changed"))
            assert stale.status_code == 400
            choices.assert_not_awaited()
            options = await http.post(foothold_page.PROFILES_PATH, data=profile)
            assert options.json() == {"sources": choices.return_value}
            choices.assert_awaited_once_with(server, plan)
            form["keep_warehouses"] = "1"
        if mode == "stale":
            apply.side_effect = ValueError()
            form.update(add_rotation="1", load="1", load_choice="yes")
        result = await http.post(foothold_page.UPDATES_PATH, data=form)
        assert result.status_code == 303
        if mode == "stale":
            assert not seam.installs and not seam.writes
            server.addMission.assert_not_awaited()
            server.loadMission.assert_not_awaited()
            return
        if mode == "default":
            choices.assert_not_awaited()
            apply.assert_not_awaited()
        else:
            apply.assert_awaited_once_with(server, plan, source)
        assert install.await_args.args[1].data == (b"MIZ" if mode == "default" else b"preserved")

    await _full_review(config_dir, monkeypatch, check)


@pytest.mark.asyncio
@pytest.mark.parametrize("config, success", [(True, True), (False, False)])
async def test_download_shows_pending_then_load_result(config_dir, monkeypatch, config, success):
    async def check(http, server, seam, form, markup):
        release = asyncio.Event()

        async def loading(*args, **kwargs):
            await release.wait()
            return success

        server.loadMission.side_effect = loading
        form.update(add_rotation="1", load="1", load_choice="yes")
        if config:
            form["update_config"] = "1"
        try:
            result = await asyncio.wait_for(http.post(foothold_page.UPDATES_PATH, data=form), 3)
            assert result.status_code == 303 and len(seam.installs) == 1
            redirected = await http.get(result.headers["location"])
            status = html.unescape(re.search(r'data-load-status="([^"]+)"', redirected.text).group(1))
            assert (await http.get(status)).json()["state"] == "pending"
            server.loadMission.assert_awaited_once()
        finally:
            release.set()
        for _ in range(20):
            await asyncio.sleep(.01)
            data = (await http.get(status)).json()
            if data["state"] != "pending":
                break
        assert data["name"] == "New.miz"
        assert data["state"] == ("loaded" if success else "failed")
        assert bool(data["message"]) != success

    await _full_review(config_dir, monkeypatch, check)


def test_download_confirmation_uses_copy_progress(config_dir, monkeypatch):
    from test_foothold_editor_ui import _BrowserPage, _shipped_css

    async def render(http, server, seam, form, markup):
        return server.name, re.sub(r"<script\b.*?</script>", "", markup, flags=re.S)

    name, markup = asyncio.run(_full_review(config_dir, monkeypatch, render))
    scripts = Path(foothold_page.__file__).parent / "static"
    with _BrowserPage("<style>" + _shipped_css() + "</style>" + markup) as page:
        page.set_default_timeout(3000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.evaluate("""() => {
          window.queries = []; window.posts = [];
          window.fetch = async (url, {body}) => {
            const task = body.get('task');
            queries.push(task);
            return Response.json(task === 'warehouses'
              ? {sources:[{name:'Previous.miz',value:'key:Previous.miz'}]}
              : {catalog:{clouds:{},halos:{},crystals:{}},library:{weather:[],options:[]}});
          };
        }""")
        for script in ("foothold.js", "review.js"):
            page.add_script_tag(path=str(scripts / script))
        page.evaluate("""() => document.addEventListener('submit', event => {
          if (!event.defaultPrevented && event.target.matches('form[data-profiles]'))
            posts.push(Object.fromEntries(new FormData(event.target, event.submitter)));
          event.preventDefault();
        })""")
        assert page.evaluate("queries") == ["library"], errors
        install = page.locator('button[value="mission"]')
        keep = page.locator('[name="keep_warehouses"]')
        source = page.locator('[name="warehouse_source"]')
        assert not keep.is_checked() and not source.is_visible()
        keep.check()
        assert install.is_disabled()
        source.select_option(label="Previous.miz")
        assert install.is_enabled() and "Previous.miz" in page.locator("[data-install-summary]").inner_text()
        page.locator('[name="add_rotation"]').check()
        page.locator('[name="load"]').check()
        install.click()
        progress = page.locator("dialog[data-batch-progress]")
        assert not progress.is_visible() and page.locator("[data-interrupt]").is_visible()
        page.locator("[data-review-dialog] [data-close]").last.click()
        assert not progress.is_visible() and page.evaluate("posts") == []
        install.click()
        page.locator("[data-accept]").click()
        assert progress.locator("progress:indeterminate").is_visible(), errors
        assert name in progress.inner_text() and "New.miz" in progress.inner_text()
        assert progress.locator(".tag").inner_text() == "1 / 1"
        page.keyboard.press("Escape")
        install.evaluate("button => button.form.requestSubmit(button)")
        assert progress.is_visible() and page.evaluate("posts.length") == 1
        assert page.evaluate("posts[0].warehouse_source") == "key:Previous.miz"
        assert page.evaluate("posts[0].update_action") == "mission"
        page.evaluate("dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
        assert not progress.is_visible()
        keep.uncheck()
        assert source.is_disabled() and "Previous.miz" not in page.locator("[data-install-summary]").inner_text()
        assert not errors


@pytest.mark.asyncio
async def test_updates_review_renders_relative_paths(config_dir, monkeypatch, tmp_path):
    seam = Seam().install(monkeypatch)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    base = f"{tmp_path}/DCS/Missions"
    asset = foothold_page.releases.ReleaseAsset(
        "Foothold_Afghanistan_v2.0.0.zip",
        f"{foothold_page.releases.RELEASE_URL}/download/v2.0.0/Foothold_Afghanistan_v2.0.0.zip",
        10, "a" * 64)
    release = foothold_page.releases.Release("v2.0.0", {asset.name: asset})
    plan = missions.MissionDownload(
        name="Foothold_Afghanistan_v2.0.0.miz", data=b"x", directory=base,
        entry="l10n/DEFAULT/Foothold Config.lua", defaults=SYNTHETIC,
        current=TargetText(path=f"{base}/Saves/Foothold Config.lua", text=SYNTHETIC,
                           present=True, revision="a" * 64),
        era="Modern", exists=False, revision="a" * 64)

    async def fake_latest():
        return release

    async def fake_review(server, asset_, tag):
        return plan

    monkeypatch.setattr(foothold_page.releases, "latest", fake_latest)
    monkeypatch.setattr(foothold_page.missions, "review_download", fake_review)
    app = _app(config_dir, [a])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        editor = await http.get(foothold_page.EDITOR_PATH
                                + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        token = token_of(editor.text)
        reply = await http.post(foothold_page.UPDATES_PATH, data={
            "_csrf_token": token, "server": a.name,
            "mission": "Foothold Afghanistan v6.7.2.miz",
            "release_tag": "v2.0.0", "update_action": "review",
            "mission_asset": asset.name})
        assert reply.status_code == 200, reply.text[:500]
        body = html.unescape(reply.text)
        assert re.search(r'type="checkbox" name="update_config"[^>]*checked', body)
        assert str(tmp_path) not in body
        assert "Missions/Saves/Foothold Config.lua" in body


@pytest.mark.asyncio
async def test_saving_a_hostile_string_quotes_it_as_one_lua_literal(config_dir, monkeypatch):
    seam = Seam().install(monkeypatch)
    seam.text = _RESTORE_GUARD_HEAD + '-- @gui label="Title"\nTitle = "Base"\n'
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a])
    stub_identity({"Admin"})
    payload = 'x"; os.execute("boom"); --\nnext'
    async with asgi_client(app) as http:
        page = await http.get(foothold_page.EDITOR_PATH
                              + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
        assert page.status_code == 200, page.text[:400]
        token = token_of(page.text)
        reply = await http.post(foothold_page.SAVE_PATH, data={
            "_csrf_token": token, "config_revision": seam.revision, "server": a.name,
            "mission": "Foothold Afghanistan v6.7.2.miz", "f.Title": payload})
        assert reply.status_code == 303
    assert len(seam.writes) == 1
    written = seam.writes[0][2]
    lines = [line for line in written.splitlines() if line.startswith("Title = ")]
    assert lines == ['Title = "x\\"; os.execute(\\"boom\\"); --\\nnext"']
    assert configdoc.check_syntax(written).ok
