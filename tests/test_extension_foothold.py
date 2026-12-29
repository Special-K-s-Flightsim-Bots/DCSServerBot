"""Foothold mission auto-update extension: selection, exact matching, files-only copy and writes.

All cases run offline over fake node/server objects and fixture `.miz` archives.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import types
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from core import Extension, Status, UploadStatus
from core.data.impl import serverimpl
from core.data.impl.serverimpl import ServerImpl
from extensions.foothold.extension import Foothold, MAP_ASSET_PREFIXES
from plugins.foothold import filesupdate, missionbatch, missions, releases
from plugins.foothold.missions import parse_mission_bytes
from test_foothold_missionbatch import BINDINGS, OLD, archive, entries, group, layout_entries, package, table

REPO_ROOT = Path(__file__).resolve().parent.parent


class LocalFiles:
    """Mapping over the real filesystem: what the node process sees when it reads locally."""

    def __init__(self, files: dict[str, bytes] | None = None):
        for path, data in (files or {}).items():
            self[path] = data

    def __setitem__(self, path: str, data: bytes) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(data)

    def __getitem__(self, path: str) -> bytes:
        return Path(path).read_bytes()


class FakeNode:
    """Agent-node double: read_file answers a staged files row id (int), write_file refuses."""

    def __init__(self, files: dict[str, bytes] | None = None, name: str = "dcs-01"):
        self.files = LocalFiles(files)
        self.name = name
        self.pool = None
        self.reads: list[str] = []
        self.writes: list[tuple[str, str, bool]] = []

    async def read_file(self, path: str):
        self.reads.append(path)
        return 42

    async def write_file(self, target: str, source: str, overwrite: bool = False):
        self.writes.append((target, source, overwrite))
        raise AssertionError("the Foothold extension must use local filesystem IO, not node.write_file")


class FakeServer:
    def __init__(self, missions_dir: str, node: FakeNode, mission_list: list[str] | None = None,
                 name: str = "Syria '82"):
        self.node = node
        self.name = name
        self.locals: dict = {}
        home = missions_dir.rstrip("/\\")
        if home.endswith("Missions"):
            home = home[:-len("Missions")].rstrip("/\\")
        self.instance = types.SimpleNamespace(name="DCS", home=home)
        self.mission_list = list(mission_list or [])
        self.replaced: list[tuple[int, str]] = []

    async def getMissionList(self) -> list[str]:
        return list(self.mission_list)

    async def replaceMission(self, idx: int, path: str) -> list[str]:
        self.replaced.append((idx, path))
        self.mission_list[idx - 1] = path
        return list(self.mission_list)


class DiskNode:
    """Agent-node double over the real temporary filesystem for the framework-path pins."""

    def __init__(self, name: str = "dcs-01"):
        self.name = name
        self.pool = None
        self.reads: list[str] = []
        self.writes: list[tuple[str, str, bool]] = []

    async def read_file(self, path: str):
        self.reads.append(path)
        return 42

    async def write_file(self, target: str, source: str, overwrite: bool = False):
        self.writes.append((target, source, overwrite))
        raise AssertionError("the Foothold extension must use local filesystem IO, not node.write_file")


class FakeBot:
    def __init__(self):
        self.entries: list[tuple[str, dict]] = []

    async def audit(self, message: str, **kwargs):
        self.entries.append((message, kwargs))


@pytest.fixture(autouse=True)
def _clear_caches():
    releases.clear_cache()
    missions.clear_cache()
    yield
    releases.clear_cache()
    missions.clear_cache()


@pytest.fixture
def audit_bot(monkeypatch):
    bot = FakeBot()
    monkeypatch.setattr(Extension, "bot", property(lambda self: bot))
    return bot


class Network:
    def __init__(self):
        self.release = None
        self.latest_error: Exception | None = None
        self.latest_calls = 0
        self.files: dict[str, bytes] = {}
        self.errors: dict[str, Exception] = {}
        self.downloads: list[str] = []

    async def latest(self):
        self.latest_calls += 1
        if self.latest_error is not None:
            raise self.latest_error
        return self.release

    async def download(self, asset, *, max_bytes: int):
        self.downloads.append(asset.name)
        if asset.name in self.errors:
            raise self.errors[asset.name]
        if asset.name in self.files:
            return self.files[asset.name]
        raise AssertionError(f"unexpected download: {asset.name}")


@pytest.fixture
def network(monkeypatch):
    net = Network()
    monkeypatch.setattr(releases, "latest", net.latest)
    monkeypatch.setattr(releases, "download", net.download)
    return net


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return output.getvalue()


def _config(release: str = "v6.7.4", map_name: str = "Afghanistan") -> bytes:
    text = (
        f"-- Foothold release: {release}\n"
        f"-- Foothold mission version: {release}\n"
        f"-- Foothold map: {map_name}\n\n"
        "PvP = false\n"
    )
    return text.encode("utf-8")


def _config_entry(variant: str) -> str:
    filename = "Foothold Config WW2.lua" if variant == "WW2" else "Foothold Config.lua"
    return f"l10n/DEFAULT/{filename}"


def _mission(release: str = "v6.7.4", map_name: str = "Afghanistan", variant: str = "Normal",
             extra: dict[str, bytes] | None = None) -> bytes:
    entries = {
        "mission": b"mission = {\n}\n",
        _config_entry(variant): _config(release, map_name),
    }
    if extra:
        entries.update(extra)
    return _zip_bytes(entries)


def _asset(name: str, data: bytes = b"asset") -> releases.ReleaseAsset:
    return releases.ReleaseAsset(
        name=name,
        url=f"https://github.com/leka1986/Lekas-Foothold/releases/download/v6.7.5/{name}",
        size=len(data),
        digest=hashlib.sha256(data).hexdigest(),
    )


def _release(tag: str, assets: list[releases.ReleaseAsset]) -> releases.Release:
    return releases.Release(tag, {asset.name: asset for asset in assets})


def _release_zip(inner_name: str, mission_bytes: bytes) -> bytes:
    return _zip_bytes({inner_name: mission_bytes})


def _extension(server: FakeServer, config: dict | None = None) -> Foothold:
    return Foothold(server, {"enabled": True} if config is None else config)  # type: ignore[arg-type]


def _full_release(network: Network, map_name: str = "Afghanistan", variant: str = "Normal",
                  tag: str = "v6.7.5", asset_name: str = "Foothold_AF_Modern_v6.7.5.zip",
                  inner_release: str | None = None, inner_map: str | None = None,
                  inner_variant: str | None = None, inner_name: str | None = None) -> tuple[str, bytes]:
    inner_name = inner_name or (asset_name[:-4] + ".miz")
    mission_bytes = _mission(inner_release or tag, inner_map or map_name, inner_variant or variant)
    asset = _asset(asset_name, _release_zip(inner_name, mission_bytes))
    network.release = _release(tag, [asset])
    network.files[asset.name] = _release_zip(inner_name, mission_bytes)
    return inner_name, mission_bytes


def _files_payload(current: bytes, tag: str, map_name: str, variant: str):
    entry = _config_entry(variant)
    config_path = entry
    config_new = _config(tag, map_name)
    script_old = b"-- old script\n"
    script_new = b"-- new local script\n"
    config_filename = entry.rsplit("/", 1)[-1]
    resource_map = (
        "mapResource = {\n"
        f'  ["FootholdConfig"] = "{config_filename}",\n'
        '  ["Script"] = "script.lua",\n'
        "}\n"
    ).encode("utf-8")
    target_mission = _mission(tag, map_name, variant)

    def member(name: str, data: bytes, key: str = "entry") -> dict:
        return {key: name, "length": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    contract = {
        "schemaVersion": 1,
        "kind": "foothold-files",
        "releaseTag": tag,
        "comparisonPolicyId": "foothold-author-files-v1",
        "blobs": [
            {**member("proof-mission", target_mission), "id": "mission_proof", "role": "compat-mission"},
            {**member("proof-resources", resource_map), "id": "rmap_proof", "role": "compat-resource-map"},
            {**member(config_path, config_new), "id": "cfg", "role": "config"},
            {**member("l10n/DEFAULT/script.lua", script_new), "id": "script", "role": "script"},
        ],
        "targets": [{
            "familyId": "test-family",
            "theatre": map_name,
            "baseLayoutId": "layout",
            "targetScriptVersion": tag.removeprefix("v"),
            "authorTargetMizSha256": "1" * 64,
            "missionProof": "mission_proof",
            "resourceMapProof": "rmap_proof",
            "replacements": [
                {"memberPath": config_path, "resourceKey": "FootholdConfig",
                 "blobId": "cfg", "configVariant": config_filename},
                {"memberPath": "l10n/DEFAULT/script.lua", "resourceKey": "Script",
                 "blobId": "script", "configVariant": None},
            ],
            "supportedSources": [{
                "sourceReleaseTag": "v6.6.0",
                "scriptVersion": "6.6.0",
                "baseLayoutId": "layout",
                "authorSourceMizSha256": hashlib.sha256(current).hexdigest(),
                "scriptMembers": [member("l10n/DEFAULT/script.lua", script_old, "memberPath")],
            }],
        }],
    }
    contract_text = json.dumps(contract, separators=(",", ":"), ensure_ascii=False)
    payload = _zip_bytes({
        "contract.json": contract_text.encode("utf-8"),
        "proof-mission": target_mission,
        "proof-resources": resource_map,
        config_path: config_new,
        "l10n/DEFAULT/script.lua": script_new,
    })
    envelope = {
        "schemaVersion": 1,
        "kind": "foothold-files-envelope",
        "releaseTag": tag,
        "contractSha256": hashlib.sha256(contract_text.encode("utf-8")).hexdigest(),
        "contract": contract,
        "payload": {
            "name": f"Foothold-files-{tag}.zip",
            "length": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        },
    }
    envelope_bytes = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return envelope_bytes, payload, config_new, script_new, resource_map, script_old


def _source_mission(tag: str, map_name: str, variant: str, script_old: bytes, resource_map: bytes,
                    release: str = "v6.7.4") -> bytes:
    return _mission(release, map_name, variant, extra={
        "l10n/DEFAULT/script.lua": script_old,
        "l10n/DEFAULT/mapResource": resource_map,
    })


# ---------------------------------------------------------------- 1. identification

@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    _zip_bytes({"mission": b"mission = {\n}\n"}),
    b"not a zip archive",
    _zip_bytes({"l10n/DEFAULT/Foothold Config.lua": b"PvP = false\n"}),
])
async def test_non_foothold_or_unparseable_mission_is_unchanged_without_network(tmp_path, network, payload):
    missions_dir = (tmp_path / "Missions").as_posix()
    path = f"{missions_dir}/Training.miz"
    node = FakeNode({path: payload})
    server = FakeServer(missions_dir, node, [path])
    ext = _extension(server)

    assert await ext.get_mission_file(path) == path
    assert network.latest_calls == 0
    assert network.downloads == []
    assert node.writes == []


# ---------------------------------------------------------------- 2. version compare

@pytest.mark.asyncio
@pytest.mark.parametrize("installed,tag", [("v6.7.5", "v6.7.5"), ("v6.7.6", "v6.7.5")])
async def test_mission_at_or_newer_than_latest_is_unchanged(tmp_path, network, installed, tag):
    missions_dir = (tmp_path / "Missions").as_posix()
    path = f"{missions_dir}/Foothold Afghanistan.miz"
    node = FakeNode({path: _mission(installed)})
    server = FakeServer(missions_dir, node, [path])
    asset = _asset("Foothold_AF_Modern_v6.7.5.zip", b"unused")
    network.release = _release(tag, [asset])
    ext = _extension(server)

    assert await ext.get_mission_file(path) == path
    assert network.downloads == []
    assert node.writes == []
    assert server.replaced == []


@pytest.fixture
def verified_release(network):
    source, left = package("v6.7.5", entries("v6.7.5"))
    incoming = entries("v6.7.7", True)
    incoming[missionbatch.ROOT + "Foothold Config.lua"] += (
        "-- ============================================================================\n"
        "-- Mission options\n"
        "-- ============================================================================\n"
        'Era = "Modern"\nPvP = true\nNewFeature = true\n'
        '-- @gui label="CAP" editor="checkboxTable" confirmSetRowsByEra="true"\n'
        'RedCapPlaneEnabled = {\n    ["Existing"] = false, -- eras = Modern;\n'
        '    ["J-11A PL-12"] = true, -- eras = Modern;\n'
        '    ["J-11A R-77"] = true, -- eras = Modern;\n'
        '    ["Su-30 R-77"] = true, -- eras = Modern;\n'
        '    ["Mirage F1EE"] = false, -- eras = Coldwar|Modern;\n}\n')
    target, right = package("v6.7.7", incoming)
    change = dict(planes=1, vehicles=1, zones=1, moose="ResKey_Action_1", scripts=BINDINGS)
    row = dict(source=left, target=right, map="Syria Extended", change=change)
    manifest = json.dumps(dict(schema=1, release="v6.7.7", transitions=[row])).encode()
    network.files.update({left["name"]: source, right["name"]: target, missionbatch.MANIFEST: manifest})
    network.release = _release("v6.7.7", [
        releases.ReleaseAsset(right["name"], f"{releases.RELEASE_URL}/download/v6.7.7/{right['name']}",
                              len(target), right["sha256"]),
        _asset(missionbatch.MANIFEST, manifest),
    ])
    return network


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["Coldwar", "Modern", "invalid", "newer"])
async def test_verified_auto_update_preserves_instance_era_and_new_items(tmp_path, verified_release, audit_bot, era):
    directory = tmp_path / "Missions"
    old = directory / "Syria 6.7.5.miz"
    new = directory / "Syria 6.7.7.miz"
    config = directory / "Saves" / "Foothold Config.lua"
    original = (f'-- Foothold release: v6.7.5\n-- ========================================\n'
                f'-- Mission options\n-- ========================================\nEra = "{era}"\nPvP = false\n'
                'RedCapPlaneEnabled = {\n    ["Existing"] = true,\n}\n').encode()
    if era == "invalid":
        original += b"broken = = 3\n"
    if era == "newer":
        original = original.replace(b"v6.7.5", b"v7.0.0")
    server = FakeServer(str(directory), FakeNode({str(old): archive(entries("v6.7.5")),
                                                 str(config): original}), [str(old)])
    result = await _extension(server).get_mission_file(str(old))
    markers = config.with_suffix(".lua.new.json")
    if era in ("invalid", "newer"):
        assert result == str(old) and not new.exists() and not markers.exists()
        assert not server.replaced and config.read_bytes() == original
        return
    assert result == str(new) and server.mission_list == [str(new)]
    saved = config.read_bytes()
    assert b"v6.7.7" in saved and b"PvP = false" in saved and f'Era = "{era}"'.encode() in saved
    assert b'["Existing"] = true' in saved
    for aircraft in ("J-11A PL-12", "J-11A R-77", "Su-30 R-77"):
        expected = "true" if era == "Modern" else "false"
        assert f'["{aircraft}"] = {expected}'.encode() in saved
    assert b'["Mirage F1EE"] = true' in saved
    assert not config.with_suffix(".lua.bak").exists()
    assert not server.node.reads and not server.node.writes
    assert missions.pending_items(markers.read_bytes(), filesupdate.digest(saved)) == {
        "NewFeature": [], "RedCapPlaneEnabled": ["J-11A PL-12", "J-11A R-77", "Su-30 R-77", "Mirage F1EE"]}
    assert not missions.pending_items(markers.read_bytes(), filesupdate.digest(original))


def _layout_doc(data, new=False, *, change=None):
    doc = missionbatch._parse(data["mission"].encode())
    # The Manager checks both the rule and its compiled load when MOOSE is renamed.
    doc["trig"].update(flag={}, conditions={}, func={}, funcStartup={},
                       actions={1: 'a_do_script_file(getValueResourceByKey("ResKey_Action_1"));'})
    doc["trigrules"][1] = dict(actions={1: dict(predicate="a_do_script_file", file="ResKey_Action_1")}, rules={})
    sam = group("Red SAM HQ-7", 100)
    point = dict(x=2, y=2, type="Turning Point", action="Off Road")
    sam.update(x=2, y=2, route=dict(points={1: point}))
    sam["units"][1].update(type="Radar", x=2, y=2)
    doc.update(theatre="Syria", coalitions={"red": {1: 81}},
               coalition={"red": {"country": {1: dict(id=81, vehicle=dict(group={1: sam}))}}})
    if change == "mizedit":
        doc.update(requiredModules={}, failures={})
    if change in ("failure defaults", "failure changes"):
        doc["failures"] = {"Stock": dict(enable=change == "failure changes" and new, prob=100)}
    if change == "formation" and new:
        point.update(action="Custom", formation_template="Spread")
        doc["customFormations"] = {1: dict(name="Spread", positions={1: dict(x=4, y=5, heading=0)})}
    if change == "formation order":
        point.update(action="Custom", formation_template="Spread")
        doc["customFormations"] = {1: dict(name="Spread", positions={1: dict(x=4, y=5, heading=0)}),
                                   2: dict(name="Close", positions={1: dict(x=2, y=3, heading=0)})}
    if change == "zone" and not new:
        doc["triggers"]["zones"][2] = dict(zoneId=2, name="Removed", type=0, x=25, y=26, radius=18)
    if change == "fleet":
        ships = {}
        for i, name in enumerate(("Carrier", "Escort"), 1):
            if new and name == "Escort":
                continue
            ship = group(name, 39 + i)
            ship["units"][1]["unitId"] = 140 + i
            ship.update(x=2, y=2, route=dict(points={1: dict(x=2, y=20 if new else 2)}))
            ship["units"][1].update(type="Ship", x=2, y=2)
            ships[i] = ship
        doc["coalition"]["red"]["country"][1]["ship"] = {"group": ships}
        data["warehouses"] = "warehouses=" + table(dict(airports={}, warehouses={
            140 + i: dict(coalition="RED", fuel=100) for i in ships}))
    return doc


def _layout_release(network, scenario=None):
    old, new = layout_entries("v6.7.5"), layout_entries("v6.7.7", True)
    doc = _layout_doc(old, change=scenario)
    old["mission"] = "mission=" + table(doc)
    new["mission"] = "mission=" + table(_layout_doc(new, True, change=scenario))
    scripts, label = BINDINGS, "Syria Extended"
    if scenario == "atlantic":
        label = "South Atlantic"
        scripts = dict(BINDINGS, ResKey_Action_82="SA_SETUP.lua")
        config = missionbatch.ROOT + "Foothold Config.lua"
        for data in (old, new):
            data["mission"] = data["mission"].replace('"Syria"', '"Falklands"')
            data[config] = data[config].replace("Syria Extended", label)
            data[missionbatch.ROOT + "SA_SETUP.lua"] = "-- setup"
            refs = scripts if data is old else dict(scripts, ResKey_Action_1=missionbatch.MOOSE)
            data[missionbatch.RESOURCE] = "mapResource=" + table(refs)
        old[config] = old[config].replace("-- Foothold mission version: v6.7.5\n", "")
    source, left = package("v6.7.5", old)
    target, right = package("v6.7.7", new)
    if scenario == "atlantic":
        for asset in (left, right):
            asset["name"] = asset["name"].replace("_SY_", "_SA_")
    change = dict(planes=0, vehicles=0, zones=2 if scenario == "zone" else 1,
                  moose="ResKey_Action_1", scripts=scripts, layout=dict(moved=0, keys={}))
    row = dict(source=left, target=right, map=label, change=change)
    manifest = json.dumps(dict(schema=2, release="v6.7.7", transitions=[row])).encode()
    name = missionbatch.LAYOUT_MANIFEST
    network.files.update({left["name"]: source, right["name"]: target, name: manifest})
    asset = releases.ReleaseAsset(right["name"], f"{releases.RELEASE_URL}/download/v6.7.7/{right['name']}",
                                  len(target), right["sha256"])
    network.release = _release("v6.7.7", [asset, _asset(name, manifest)])
    return old, doc


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["atlantic", "conflicting version", "another map"])
async def test_auto_layout_legacy_version_exception(tmp_path, network, audit_bot, case):
    old, _ = _layout_release(network, "atlantic" if case != "another map" else None)
    config = missionbatch.ROOT + "Foothold Config.lua"
    if case == "conflicting version":
        old[config] = "-- Foothold mission version: v6.7.4\n" + old[config]
    if case == "another map":
        old[config] = old[config].replace("-- Foothold mission version: v6.7.5\n", "")
    path = str(tmp_path / "Training 6.7.5.miz")
    original = archive(old)
    server = FakeServer(str(tmp_path), FakeNode({path: original}), [path])
    updated = await _extension(server).get_mission_file(path)
    assert Path(path).read_bytes() == original
    if case == "atlantic":
        assert updated != path and server.mission_list == [updated]
        assert parse_mission_bytes(Path(updated).read_bytes()).mission_version == "v6.7.7"
    else:
        assert updated == path and not server.replaced and not (tmp_path / "Saves").exists()
        assert set(network.downloads) <= {missionbatch.LAYOUT_MANIFEST}


@pytest.mark.asyncio
async def test_auto_layout_accepts_mizedit_save_without_original(tmp_path, network, audit_bot, monkeypatch):
    from core import mizfile
    from core.services.registry import ServiceRegistry

    local, _ = _layout_release(network, "mizedit")
    primary = tmp_path / "Syria 6.7.5.miz"
    server = FakeServer(str(tmp_path), FakeNode({str(primary): archive(local)}), [str(primary)])
    with monkeypatch.context() as context:
        context.setattr(ServiceRegistry, "get", lambda *_: server)
        context.setattr(mizfile, "THEATRES", {"Syria": (0, 0)})
        miz = mizfile.MizFile(str(primary))
        miz.apply_preset([{"requiredModules": []}, {"failures": []}])
        miz.save()
    original = primary.read_bytes()
    with zipfile.ZipFile(primary) as saved:
        assert b"requiredModules = {}" in saved.read("mission")
        stock = saved.read("warehouses")
    updated = tmp_path / "Syria 6.7.7.miz"
    assert await _extension(server).get_mission_file(str(primary)) == str(updated)
    assert server.mission_list == [str(updated)] and primary.read_bytes() == original
    with zipfile.ZipFile(updated) as result:
        assert result.read("warehouses") == stock
        assert missionbatch._parse(result.read("mission"))["triggers"]["zones"][1]["radius"] == 15


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["missing", "enabled", "extra setting", "release change"])
async def test_files_only_keeps_unmanaged_settings_without_review(tmp_path, network, audit_bot, setting):
    old, doc = _layout_release(network, "failure changes" if setting == "release change" else "failure defaults")
    if setting == "missing":
        del doc["failures"]
    elif setting == "enabled":
        doc["failures"]["Local"] = dict(enable=True, prob=35)
    elif setting == "extra setting":
        doc["futureEditorSetting"] = {"local": True}
    old["mission"] = "mission=" + table(doc)
    original = archive(old)
    manifest = network.files[missionbatch.LAYOUT_MANIFEST]
    rule, = missionbatch.catalog(manifest, network.release).values()
    plan = missionbatch.prepare(rule, network.files[rule.source.name], network.files[rule.target.name], manual=True)
    review = missionbatch.ManualChanges()
    missionbatch._review_or_build(plan, original, review=True, manual=review)
    assert review == missionbatch.ManualChanges()

    primary = tmp_path / "Syria 6.7.5.miz"
    server = FakeServer(str(tmp_path), FakeNode({str(primary): original}), [str(primary)])
    updated = tmp_path / "Syria 6.7.7.miz"
    assert await _extension(server).get_mission_file(str(primary)) == str(updated)
    assert primary.read_bytes() == original
    with zipfile.ZipFile(updated) as result:
        saved = missionbatch._parse(result.read("mission"))
        for key in ("failures", "futureEditorSetting"):
            assert saved.get(key) == doc.get(key)
        assert saved["triggers"]["zones"][1]["radius"] == 15


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["stock", "zone", "formation", "formation order", "managed script"])
async def test_auto_layout_update_keeps_original_warehouse(tmp_path, network, audit_bot, change):
    old, doc = _layout_release(network, change)
    if change == "formation order":
        # A previous files-only update appended the same definitions in alphabetical order.
        forms = doc["customFormations"]
        forms[1], forms[2] = forms[2], forms[1]
        old["mission"] = "mission=" + table(doc)
    if change == "managed script":
        old[missionbatch.ROOT + OLD] = "local edit"
    primary = tmp_path / "Syria 6.7.5.miz"
    backup = tmp_path / ".dcssb" / (primary.name + ".orig")
    local = old["warehouses"].replace("RED", "BLUE").replace("100", "35")
    files = {str(primary): archive(old), str(backup): archive(dict(old, warehouses=local))}
    server = FakeServer(str(tmp_path), FakeNode(files), [str(primary)])
    updated = tmp_path / "Syria 6.7.7.miz"
    assert await _extension(server).get_mission_file(str(primary)) == str(updated)
    assert server.mission_list == [str(updated)]
    assert all(Path(path).read_bytes() == data for path, data in files.items())
    with zipfile.ZipFile(updated) as result:
        assert result.read("warehouses") == local.encode()
        assert b'["radius"]=15' in result.read("mission")
        assert result.read(missionbatch.ROOT + missionbatch.MOOSE) == b"v6.7.7"
        doc = missionbatch._parse(result.read("mission"))
        assert set(doc["triggers"]["zones"]) == {1}
        if change == "formation order":
            assert doc["customFormations"] == forms
        if change == "formation":
            sam = doc["coalition"]["red"]["country"][1]["vehicle"]["group"][1]
            assert sam["route"]["points"][1]["formation_template"] == doc["customFormations"][1]["name"] == "Spread"


@pytest.mark.asyncio
@pytest.mark.parametrize("modified", [False, True])
async def test_auto_fleet_update_retires_only_unmodified_ships(tmp_path, network, audit_bot, modified):
    local, doc = _layout_release(network, "fleet")
    if modified:
        doc["coalition"]["red"]["country"][1]["ship"]["group"][2]["units"][1]["heading"] = 1
        local["mission"] = "mission=" + table(doc)
    local["warehouses"] = "warehouses=" + table(dict(airports={142: dict(fuel=10)},
                                                    warehouses={141: dict(fuel=27), 142: dict(fuel=8)}))
    path = str(tmp_path / "Syria 6.7.5.miz")
    original = archive(local)
    server = FakeServer(str(tmp_path), FakeNode({path: original}), [path])
    updated = await _extension(server).get_mission_file(path)
    assert Path(path).read_bytes() == original
    if modified:
        assert updated == path and server.mission_list == [path] and not server.replaced
        assert not (tmp_path / "Syria 6.7.7.miz").exists()
        assert "Review the mission" in audit_bot.entries[0][0]
        return
    assert updated != path and server.mission_list == [updated]
    with zipfile.ZipFile(updated) as result:
        mission = missionbatch._parse(result.read("mission"))
        ships = mission["coalition"]["red"]["country"][1]["ship"]["group"]
        assert list(ships) == [1] and ships[1]["route"]["points"][1]["y"] == 20
        assert missionbatch._parse(result.read("warehouses"), b"warehouses") == {
            "airports": {142: {"fuel": 10}}, "warehouses": {141: {"fuel": 27}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["startup", "delayed", "custom group"])
async def test_auto_layout_leaves_manager_confirmations_for_review(tmp_path, network, audit_bot, change):
    local, doc = _layout_release(network)
    if change == "custom group":
        extra = group("Local support", 200)
        extra.update(x=10, y=20)
        extra["units"][1].update(type="Truck", x=10, y=20)
        doc["coalition"]["red"]["country"][1]["vehicle"]["group"][2] = extra
    else:
        key = "ResKey_Action_88"
        local[missionbatch.RESOURCE] = "mapResource=" + table({**BINDINGS, key: "Local.lua"})
        local[missionbatch.ROOT + "Local.lua"] = "-- custom"
        late = change == "delayed"
        doc["trigrules"][2] = dict(predicate="triggerOnce" if late else "triggerStart", eventlist="",
                                   rules={1: dict(predicate="c_time_after", seconds=5)} if late else {},
                                   actions={1: dict(predicate="a_do_script_file", file=key)})
        trig = doc["trig"]
        trig["flag"][2] = True
        trig["conditions"][2] = "return(c_time_after(5) )" if late else "return(true)"
        trig["actions"][2] = f'a_do_script_file(getValueResourceByKey("{key}"));' + (
            " mission.trig.func[2]=nil;" if late else "")
        trig["func" if late else "funcStartup"][2] = "if mission.trig.conditions[2]() then mission.trig.actions[2]() end"
    local["mission"] = "mission=" + table(doc)
    original = archive(local)
    rule = missionbatch.catalog(network.files[missionbatch.LAYOUT_MANIFEST], network.release)["v6.7.5", "Syria Extended"]
    plan = missionbatch.prepare(rule, network.files[rule.source.name], network.files[rule.target.name], manual=True)
    review = missionbatch.ManualChanges()
    missionbatch._review_or_build(plan, original, review=True, manual=review)
    assert review.custom if change == "custom group" else review.scripts

    path = str(tmp_path / "Syria 6.7.5.miz")
    server = FakeServer(str(tmp_path), FakeNode({path: original}), [path])
    assert await _extension(server).get_mission_file(path) == path
    assert server.mission_list == [path] and not server.replaced
    assert {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == {path: original}
    assert "Review the mission" in audit_bot.entries[0][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["both", "v2 only", "invalid v2", "unverified v2", "edited config"])
async def test_auto_update_uses_web_catalog_without_bypassing_review(tmp_path, verified_release, audit_bot, case):
    net = verified_release
    v1, v2 = missionbatch.MANIFEST, missionbatch.LAYOUT_MANIFEST
    doc = json.loads(net.files[v1])
    doc["schema"] = 2
    net.files[v2] = b"{}" if case == "invalid v2" else json.dumps(doc).encode()
    assets = dict(net.release.assets)
    if case == "v2 only":
        del assets[v1]
    if case == "unverified v2":
        net.release = releases.Release(net.release.tag, assets, frozenset({v2}))
    else:
        assets[v2] = _asset(v2, net.files[v2])
        net.release = releases.Release(net.release.tag, assets)

    path = str(tmp_path / "Syria 6.7.5.miz")
    new = tmp_path / "Syria 6.7.7.miz"
    local = entries("v6.7.5")
    if case == "edited config":
        local[missionbatch.ROOT + "Foothold Config.lua"] += '\nEra = "Coldwar"\n'
    original = archive(local)
    server = FakeServer(str(tmp_path), FakeNode({path: original}), [path])
    result = await _extension(server).get_mission_file(path)
    assert Path(path).read_bytes() == original
    assert v1 not in net.downloads
    if case in ("both", "v2 only"):
        assert result == str(new) and server.mission_list == [str(new)]
        assert parse_mission_bytes(new.read_bytes()).release == "v6.7.7"
        assert net.downloads == [v2, "Foothold_SY_v6.7.5.zip", "Foothold_SY_v6.7.7.zip"]
    else:
        assert result == path and server.mission_list == [path] and not server.replaced
        assert not new.exists() and not (tmp_path / "Saves").exists()
        assert "No verified update" in audit_bot.entries[0][0]


@pytest.mark.asyncio
async def test_verified_variants_keep_separate_slots_and_custom_files(tmp_path, verified_release, audit_bot):
    old = [str(tmp_path / name) for name in ("Syria Day 6.7.5.miz", "Syria Night.miz")]
    new = [str(tmp_path / name) for name in ("Syria Day 6.7.7.miz", "Syria Night_6.7.7.miz")]
    originals = {name: archive({**entries("v6.7.5"), "DTC/Player.dtc": bytes([i]),
                                missionbatch.ROOT + "dictionary": f"Briefing {i}"})
                 for i, name in enumerate(old)}
    server = FakeServer(str(tmp_path), FakeNode(originals), old)
    ext = _extension(server)
    for i, name in enumerate(old):
        assert await ext.get_mission_file(name) == new[i]
        assert Path(name).read_bytes() == originals[name]
        with zipfile.ZipFile(new[i]) as result:
            assert result.read("DTC/Player.dtc") == bytes([i])
            assert result.read(missionbatch.ROOT + "dictionary") == f"Briefing {i}".encode()
            assert result.read(missionbatch.ROOT + missionbatch.MOOSE) == b"v6.7.7"
            assert b"RED_B" in result.read("mission")
        assert await ext.get_mission_file(new[i]) == new[i]
    assert server.mission_list == new
    assert len(audit_bot.entries) == 2
    assert server.node.reads == [] and server.node.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["no rule", "stamp", "missing script", "manifest", "checksum", "target",
                                     "backup", "working copy", "download", "missing digest"])
async def test_unverified_update_keeps_slot_and_warns_once(tmp_path, verified_release, audit_bot, caplog, problem):
    net = verified_release
    path = str(tmp_path / "Syria 6.7.5.miz")
    local = entries("v6.7.4" if problem == "no rule" else "v6.7.5")
    if problem == "missing script":
        del local[missionbatch.ROOT + OLD]
    if problem == "stamp":
        key = missionbatch.ROOT + "Foothold Config.lua"
        local[key] = local[key].replace("version: v6.7.5", "version: v6.7.4")
    if problem == "manifest":
        net.files[missionbatch.MANIFEST] = b"{}"
    if problem == "checksum":
        net.files["Foothold_SY_v6.7.5.zip"] = b"bad"
    if problem == "download":
        net.errors["Foothold_SY_v6.7.7.zip"] = ValueError("unavailable")
    if problem == "missing digest":
        assets = [dict(name=a.name, size=a.size, state="uploaded",
                       browser_download_url=f"{releases.RELEASE_URL}/download/v6.7.7/{a.name}",
                       digest=None if a.name == missionbatch.MANIFEST else f"sha256:{a.digest}")
                  for a in net.release.assets.values()]
        net.release = releases.parse_release(json.dumps(
            dict(tag_name="v6.7.7", draft=False, prerelease=False, assets=assets)).encode())
    files = {path: archive(local)}
    if problem in ("target", "backup", "working copy"):
        folder = tmp_path if problem == "target" else tmp_path / ".dcssb"
        suffix = ".orig" if problem == "backup" else ""
        files[str(folder / ("Syria 6.7.7.miz" + suffix))] = archive(entries("v6.7.7", True))
    # A stock release file must never short-circuit verification of a custom mission.
    files[str(tmp_path / "Foothold_SY_v6.7.7.miz")] = archive(entries("v6.7.7", True))
    server = FakeServer(str(tmp_path), FakeNode(files), [path])
    ext = _extension(server)
    for _ in range(2):
        assert await ext.get_mission_file(path) == path
    assert server.mission_list == [path] and not server.replaced
    assert {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == files
    assert len(audit_bot.entries) == 1
    assert "Syria 6.7.5.miz" in audit_bot.entries[0][0] and "v6.7.7" in audit_bot.entries[0][0]
    assert any(r.levelno == logging.WARNING for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["refused", "ignored", "config", "concurrent edit"])
async def test_failed_handoff_keeps_config_and_allows_retry(tmp_path, verified_release, audit_bot, failure):
    from core.utils import configwrite

    folder = tmp_path / "Missions"
    old, new = folder / "Syria 6.7.5.miz", folder / "Syria 6.7.7.miz"
    config = folder / "Saves" / "Foothold Config.lua"
    original = archive(entries("v6.7.5"))
    saved = b'-- Foothold release: v6.7.5\nEra = "Modern"\nPvP = false\n'
    edited = saved.replace(b"false", b"true")
    server = FakeServer(str(folder), FakeNode({str(old): original, str(config): saved}), [str(old)])
    worker = _extension(server)
    replace = server.replaceMission
    write = configwrite._atomic_write

    async def switch(index, path):
        if failure == "refused":
            raise RuntimeError("mission list busy")
        if failure == "ignored":
            return [str(old)]
        return await replace(index, path)

    def write_config(path, *args, **kwargs):
        if failure == "config" and path == config:
            raise PermissionError("locked Config")
        write(path, *args, **kwargs)
        if failure == "concurrent edit" and path.name.endswith(".new.json"):
            config.write_bytes(edited)

    with mock.patch.object(server, "replaceMission", switch), mock.patch.object(configwrite, "_atomic_write", write_config):
        assert await worker.get_mission_file(str(old)) == str(old)
    assert server.mission_list == [str(old)] and old.read_bytes() == original
    assert config.read_bytes() == (edited if failure == "concurrent edit" else saved)
    assert not new.exists() and not config.with_suffix(".lua.new.json").exists()
    assert audit_bot.entries and all("updated mission" not in msg for msg, _ in audit_bot.entries)
    assert await worker.get_mission_file(str(old)) == str(new)
    assert server.mission_list == [str(new)] and new.exists()
    assert b"v6.7.7" in config.read_bytes()
    assert (b"PvP = true" in config.read_bytes()) == (failure == "concurrent edit")
    assert sum("updated mission" in msg for msg, _ in audit_bot.entries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "ambiguous", "path alias", "file edited", "rollback refused"])
async def test_rotation_identity_and_recovery_boundaries(tmp_path, verified_release, audit_bot, case):
    old, new = tmp_path / "Syria 6.7.5.miz", tmp_path / "Syria 6.7.7.miz"
    alias = str(tmp_path / ".dcssb" / old.name.upper())
    slots = {"missing": [], "ambiguous": [str(old), alias], "path alias": [alias]}.get(case, [str(old)])
    server = FakeServer(str(tmp_path), FakeNode({str(old): archive(entries("v6.7.5"))}), slots.copy())
    config = Path(await missions.saves_path(server, missions.ConfigTarget("Normal")))
    replace = server.replaceMission

    async def switch(index, path):
        if case == "file edited":
            new.write_bytes(b"another writer")
            return slots
        if case == "rollback refused":
            if path == str(old):
                raise RuntimeError("slot busy")
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_bytes(b"new local Config")
        return await replace(index, path)

    server.replaceMission = switch
    result = await _extension(server).get_mission_file(str(old))
    success = case == "path alias"
    assert result == str(new if success else old)
    assert len(audit_bot.entries) == 1
    assert ("updated mission" in audit_bot.entries[0][0]) == success
    if case == "rollback refused":
        assert server.mission_list == [str(new)] and new.exists()
        assert config.read_bytes() == b"new local Config"
        assert "could not confirm" in audit_bot.entries[0][0]
    elif success:
        assert server.mission_list == [str(new)] and config.exists()
    else:
        assert server.mission_list == slots and not server.replaced and not config.exists()
        if case == "file edited":
            assert new.read_bytes() == b"another writer"
        else:
            assert not new.exists()


@pytest.mark.asyncio
async def test_simultaneous_verified_loads_use_one_confirmed_result(tmp_path, verified_release, audit_bot):
    old, new = str(tmp_path / "Syria 6.7.5.miz"), str(tmp_path / "Syria 6.7.7.miz")
    server = FakeServer(str(tmp_path), FakeNode({old: archive(entries("v6.7.5"))}), [old])
    worker = _extension(server)
    assert await asyncio.gather(worker.get_mission_file(old), worker.get_mission_file(old)) == [new, new]
    assert server.replaced == [(1, new)] and len(audit_bot.entries) == 1


@pytest.mark.asyncio
async def test_auto_update_and_editor_save_share_the_revision_check(tmp_path, verified_release, audit_bot):
    from core.utils import configwrite
    from threading import Event

    folder = tmp_path / "Missions"
    old = str(folder / "Syria 6.7.5.miz")
    config = folder / "Saves" / "Foothold Config.lua"
    saved = b'-- Foothold release: v6.7.5\nEra = "Modern"\nPvP = false\n'
    node = FakeNode({old: archive(entries("v6.7.5")), str(config): saved})
    server = FakeServer(str(folder), node, [old])
    node.read_file = mock.AsyncMock(side_effect=lambda path: Path(path).read_bytes())
    staged, proceed = Event(), Event()
    write = configwrite._atomic_write

    def pause_on_markers(path, *args, **kwargs):
        write(path, *args, **kwargs)
        if path.name.endswith(".new.json"):
            staged.set()
            assert proceed.wait(10)

    with mock.patch.object(configwrite, "_atomic_write", pause_on_markers):
        automatic = asyncio.create_task(_extension(server).get_mission_file(old))
        try:
            assert await asyncio.to_thread(staged.wait, 10)
            locking = asyncio.Event()
            lock = missions.config_write_lock

            def saving(node, path):
                locking.set()
                return lock(node, path)

            with mock.patch.object(missions, "config_write_lock", saving):
                editor = asyncio.create_task(missions.write_target(
                    server, missions.ConfigTarget("Normal"), saved.decode().replace("false", "true"),
                    expected_revision=filesupdate.digest(saved)))
                await asyncio.wait_for(locking.wait(), 5)
                assert not editor.done()
                node.read_file.assert_not_called()
        finally:
            proceed.set()
        assert await automatic == str(folder / "Syria 6.7.7.miz")
        result = await editor
    assert not result.ok and result.status == "stale"
    assert b"PvP = false" in config.read_bytes() and b"v6.7.7" in config.read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["busy", "settings locked", "timeout applied", "timeout refused",
                                     "timeout unknown", "accepted"])
async def test_rotation_confirmation_at_start_and_reload(tmp_path, verified_release, audit_bot, outcome):
    class Settings(dict):
        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            if outcome == "settings locked":
                raise PermissionError("serverSettings.lua locked")

        set_cached = dict.__setitem__

    old = str(tmp_path / "Missions" / "Syria 6.7.5.miz")
    new = str(tmp_path / "Missions" / "Syria 6.7.7.miz")
    server = object.__new__(ServerImpl)
    server.name = "Syria"
    server._instance = types.SimpleNamespace(home=str(tmp_path))
    server.node = FakeNode({old: archive(entries("v6.7.5"))})
    server.node.locals = {}
    server.log = logging.getLogger("tests.load.foothold")
    server.locals = {}
    server._settings = Settings(missionList=[old], listStartIndex=1, current=1)
    server.current_mission = types.SimpleNamespace(filename=old)
    startup = outcome in ("busy", "settings locked")
    server._status = Status.LOADING if startup else Status.RUNNING
    server.is_running = mock.AsyncMock(return_value=outcome == "busy")
    server.extensions = {"Foothold": _extension(server)}
    server.wait_for_status_change = mock.AsyncMock()
    commands = []

    async def dcs(message, **kwargs):
        commands.append(message)
        if message["command"] == "replaceMission":
            assert message["index"] == 1 and message["path"] == new
            assert not audit_bot.entries
            if outcome.startswith("timeout"):
                raise TimeoutError()
            return {"missionList": [new]}
        if message["command"] == "listMissions":
            if outcome == "timeout unknown":
                raise TimeoutError()
            return {"missionList": [new if outcome == "timeout applied" else old], "listStartIndex": 1}
        return {"result": 0}

    server.send_to_dcs_sync = dcs
    success = outcome in ("accepted", "timeout applied")
    selected = new if success else old
    with mock.patch.object(serverimpl, "_record_launched_preset", mock.AsyncMock()):
        if startup:
            assert await server.apply_mission_changes(use_orig=True) == old
        else:
            assert await server.loadMission(1, modify_mission=True, use_orig=True)
            assert sum(cmd["command"] == "replaceMission" for cmd in commands) == 1
            assert commands[-1] == {"command": "startMission", "filename": selected}
    assert server.settings["missionList"] == [selected]
    assert Path(new).exists() == (success or outcome == "timeout unknown")
    assert (tmp_path / "Missions/Saves/Foothold Config.lua").exists() == success
    assert len(audit_bot.entries) == 1
    assert ("updated mission" in audit_bot.entries[0][0]) == success


@pytest.mark.asyncio
@pytest.mark.parametrize("working_copy", [False, True])
async def test_verified_copy_uses_original_before_presets(tmp_path, verified_release, audit_bot, working_copy):
    primary = tmp_path / "Team.dcssb-test" / "Syria 6.7.5.miz"
    working = primary.parent / ".dcssb" / primary.name
    backup = str(working) + ".orig"
    selected = str(working if working_copy else primary)
    original = archive({**entries("v6.7.5"), "DTC/Player.dtc": b"data", missionbatch.ROOT + OLD: "edited script",
                        missionbatch.ROOT + "dictionary": "briefing before presets"})
    live = archive({**entries("v6.7.5"), "mission": b"mission={weather={}}",
                    missionbatch.ROOT + "alarm.ogg": b"sound"})
    files = {str(primary): live, str(working): live, backup: original}
    server = FakeServer(str(tmp_path), FakeNode(files), [selected])
    target = primary.with_name("Syria 6.7.7.miz")
    assert await _extension(server).get_mission_file(selected) == str(target)
    assert server.mission_list == [str(target)]
    assert all(Path(path).read_bytes() == data for path, data in files.items())
    with zipfile.ZipFile(target) as copy:
        assert copy.read("DTC/Player.dtc") == b"data"
        assert copy.read(missionbatch.ROOT + missionbatch.MOOSE) == b"v6.7.7"
        assert missionbatch.ROOT + OLD not in copy.namelist()
        assert copy.read(missionbatch.ROOT + "dictionary") == b"briefing before presets"
        assert missionbatch.ROOT + "alarm.ogg" not in copy.namelist()
        assert b"RED_B" in copy.read("mission")


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["missing script", "unreadable", "changed", "removed", "appeared"])
async def test_bad_or_changed_original_keeps_live_mission(tmp_path, verified_release, audit_bot, problem, caplog):
    primary = tmp_path / "Syria 6.7.5.miz"
    backup = tmp_path / ".dcssb" / (primary.name + ".orig")
    live = archive(entries("v6.7.5"))
    files = {str(primary): live}
    if problem != "appeared":
        files[str(backup)] = live
    if problem == "missing script":
        original = entries("v6.7.5")
        del original[missionbatch.ROOT + OLD]
        files[str(backup)] = archive(original)
    if problem == "unreadable":
        files[str(backup)] = b"invalid"
    server = FakeServer(str(tmp_path), FakeNode(files), [str(primary)])
    download = releases.download

    async def change_source(*args, **kwargs):
        if problem == "changed":
            backup.write_bytes(b"changed")
        elif problem == "removed":
            backup.unlink(missing_ok=True)
        elif problem == "appeared":
            server.node.files[str(backup)] = live
        return await download(*args, **kwargs)

    with mock.patch.object(releases, "download", change_source):
        assert await _extension(server).get_mission_file(str(primary)) == str(primary)
    assert not server.replaced and primary.read_bytes() == live
    assert not (tmp_path / "Syria 6.7.7.miz").exists()
    assert any(r.levelno == logging.WARNING for r in caplog.records)


@pytest.mark.asyncio
async def test_verified_copy_rechecks_source_after_downloading(tmp_path, verified_release, audit_bot):
    path = tmp_path / "Syria 6.7.5.miz"
    local = entries("v6.7.5")
    server = FakeServer(str(tmp_path), FakeNode({str(path): archive(local)}), [str(path)])
    changed = archive({**local, "DTC/New.dtc": b"changed"})
    download = releases.download

    async def change_source(*args, **kwargs):
        path.write_bytes(changed)
        return await download(*args, **kwargs)

    with mock.patch.object(releases, "download", change_source):
        assert await _extension(server).get_mission_file(str(path)) == str(path)
    assert not server.replaced and len(audit_bot.entries) == 1
    assert path.read_bytes() == changed and not (tmp_path / "Syria 6.7.7.miz").exists()


# ---------------------------------------------------------------- 3. outdated update

@pytest.mark.asyncio
async def test_outdated_mission_selects_matching_asset_and_replaces_the_slot(tmp_path, network, caplog, audit_bot):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    other = f"{missions_dir}/Other.miz"
    old_bytes = _mission("v6.7.4")
    node = FakeNode({old: old_bytes, other: b"other"})
    server = FakeServer(missions_dir, node, [other, old])
    inner_name, new_bytes = _full_release(network)
    ext = _extension(server)

    with caplog.at_level(logging.INFO):
        result = await ext.get_mission_file(old)

    new_path = f"{missions_dir}/{inner_name}"
    assert result == new_path
    assert Path(old).read_bytes() == old_bytes, "the old mission file must stay byte-identical"
    assert Path(new_path).read_bytes() == new_bytes
    assert node.reads == [] and node.writes == [], "the extension must not call node file IO"
    assert server.replaced == [(2, new_path)]
    assert server.mission_list == [other, new_path]
    assert any("Foothold Afghanistan v6.7.4.miz" in r.getMessage()
               and inner_name in r.getMessage() and "v6.7.5" in r.getMessage()
               for r in caplog.records if r.levelno == logging.INFO)
    assert audit_bot.entries and "v6.7.5" in audit_bot.entries[0][0]
    assert audit_bot.entries[0][1].get("server") is server


# ---------------------------------------------------------------- 4. reuse downloaded file

@pytest.mark.asyncio
async def test_existing_release_file_is_reused_with_no_download(tmp_path, network):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    inner_name = "Foothold_AF_Modern_v6.7.5.miz"
    new_path = f"{missions_dir}/{inner_name}"
    new_bytes = _mission("v6.7.5")
    node = FakeNode({old: _mission("v6.7.4"), new_path: new_bytes})
    server = FakeServer(missions_dir, node, [old])
    asset = _asset("Foothold_AF_Modern_v6.7.5.zip", b"unused")
    network.release = _release("v6.7.5", [asset])
    ext = _extension(server)

    assert await ext.get_mission_file(old) == new_path
    assert network.downloads == []
    assert node.writes == []
    assert server.replaced == [(1, new_path)]
    assert node.files[old] == _mission("v6.7.4")


# ---------------------------------------------------------------- 5. files-only vs full asset

@pytest.mark.asyncio
@pytest.mark.parametrize("with_original", [False, True])
async def test_files_only_eligible_source_uses_patch_payload_only(tmp_path, network, with_original):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    tag = "v6.7.5"
    placeholder = _mission("v6.7.4", extra={"l10n/DEFAULT/script.lua": b"-- old script\n"})
    _, _, _, _, resource_map, script_old = _files_payload(placeholder, tag, "Afghanistan", "Normal")
    current = _source_mission(tag, "Afghanistan", "Normal", script_old, resource_map)
    envelope_bytes, payload_bytes, config_new, script_new, _, _ = _files_payload(
        current, tag, "Afghanistan", "Normal")
    live = _mission("v6.7.4", extra={"l10n/DEFAULT/alarm.ogg": b"preset sound"}) if with_original else current
    node = FakeNode({old: live})
    if with_original:
        node.files[str(Path(old).parent / ".dcssb" / (Path(old).name + ".orig"))] = current
    server = FakeServer(missions_dir, node, [old])
    asset_name = "Foothold_AF_Modern_v6.7.5.zip"
    manifest = _asset("foothold-files.json", envelope_bytes)
    package = _asset(f"Foothold-files-{tag}.zip", payload_bytes)
    mission_asset = _asset(asset_name, b"full-asset-unused")
    network.release = _release(tag, [manifest, package, mission_asset])
    network.files[manifest.name] = envelope_bytes
    network.files[package.name] = payload_bytes
    ext = _extension(server)

    result = await ext.get_mission_file(old)

    new_path = f"{missions_dir}/{asset_name[:-4]}.miz"
    assert result == new_path
    assert network.downloads == [manifest.name, package.name]
    assert asset_name not in network.downloads
    assert node.reads == [] and node.writes == []
    assert Path(old).read_bytes() == live
    new_bytes = node.files[new_path]
    with zipfile.ZipFile(io.BytesIO(new_bytes)) as archive:
        assert archive.read(_config_entry("Normal")) == config_new
        assert archive.read("l10n/DEFAULT/script.lua") == script_new
    parsed = parse_mission_bytes(new_bytes)
    assert parsed is not None and parsed.release == tag and parsed.map == "Afghanistan"
    assert missions.config_variant(parsed.config_entry, parsed.map) == "Normal"


@pytest.mark.asyncio
async def test_repacked_source_falls_back_to_the_full_release_asset(tmp_path, network):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    tag = "v6.7.5"
    placeholder = _mission("v6.7.4", extra={"l10n/DEFAULT/script.lua": b"-- old script\n"})
    _, _, _, _, resource_map, script_old = _files_payload(placeholder, tag, "Afghanistan", "Normal")
    listed_source = _source_mission(tag, "Afghanistan", "Normal", script_old, resource_map)
    envelope_bytes, payload_bytes, _, _, _, _ = _files_payload(listed_source, tag, "Afghanistan", "Normal")
    repacked = _source_mission(tag, "Afghanistan", "Normal", b"-- edited\n", resource_map)
    node = FakeNode({old: repacked})
    server = FakeServer(missions_dir, node, [old])
    asset_name = "Foothold_AF_Modern_v6.7.5.zip"
    manifest = _asset("foothold-files.json", envelope_bytes)
    package = _asset(f"Foothold-files-{tag}.zip", payload_bytes)
    mission_asset = _asset(asset_name, b"unused")
    network.release = _release(tag, [manifest, package, mission_asset])
    network.files[manifest.name] = envelope_bytes
    network.files[package.name] = payload_bytes
    inner_name = asset_name[:-4] + ".miz"
    new_bytes = _mission(tag)
    network.files[asset_name] = _release_zip(inner_name, new_bytes)
    ext = _extension(server)

    result = await ext.get_mission_file(old)

    assert result == f"{missions_dir}/{inner_name}"
    assert network.downloads == [manifest.name, asset_name]
    assert package.name not in network.downloads
    assert node.files[f"{missions_dir}/{inner_name}"] == new_bytes


# ---------------------------------------------------------------- 6. mismatches

@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"inner_map": "Caucasus"},
    {"inner_variant": "WW2"},
    {"inner_release": "v6.7.4"},
])
async def test_inner_mission_mismatch_is_unchanged_and_warns_once(tmp_path, network, caplog, kwargs):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    node = FakeNode({old: _mission("v6.7.4")})
    server = FakeServer(missions_dir, node, [old])
    _full_release(network, **kwargs)
    ext = _extension(server)

    with caplog.at_level(logging.WARNING, logger="extensions.foothold.extension"):
        assert await ext.get_mission_file(old) == old
        assert await ext.get_mission_file(old) == old

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING
                and r.name == "extensions.foothold.extension.Foothold"]
    assert len(warnings) == 1
    assert node.writes == []
    assert server.replaced == []


@pytest.mark.asyncio
async def test_no_matching_asset_is_unchanged_and_warns_once(tmp_path, network, caplog):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    node = FakeNode({old: _mission("v6.7.4")})
    server = FakeServer(missions_dir, node, [old])
    network.release = _release("v6.7.5", [_asset("Foothold_CA_Modern_v6.7.5.zip")])
    ext = _extension(server)

    with caplog.at_level(logging.WARNING, logger="extensions.foothold.extension"):
        assert await ext.get_mission_file(old) == old
        assert await ext.get_mission_file(old) == old

    assert network.downloads == []
    warnings = [r for r in caplog.records if r.name == "extensions.foothold.extension.Foothold"]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_ambiguous_assets_are_unchanged_and_warn_once(tmp_path, network, caplog):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    node = FakeNode({old: _mission("v6.7.4")})
    server = FakeServer(missions_dir, node, [old])
    network.release = _release("v6.7.5", [
        _asset("Foothold_AF_Modern_v6.7.5.zip"),
        _asset("Foothold_AF_ColdWar_v6.7.5.zip"),
    ])
    ext = _extension(server)

    with caplog.at_level(logging.WARNING, logger="extensions.foothold.extension"):
        assert await ext.get_mission_file(old) == old
        assert await ext.get_mission_file(old) == old

    assert network.downloads == []
    warnings = [r for r in caplog.records if r.name == "extensions.foothold.extension.Foothold"]
    assert len(warnings) == 1


# ---------------------------------------------------------------- 7. failures never block

@pytest.mark.asyncio
async def test_latest_release_failure_is_unchanged_and_warns_once(tmp_path, network, caplog):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    node = FakeNode({old: _mission("v6.7.4")})
    server = FakeServer(missions_dir, node, [old])
    network.latest_error = ValueError("GitHub is unreachable")
    ext = _extension(server)

    with caplog.at_level(logging.WARNING, logger="extensions.foothold.extension"):
        assert await ext.get_mission_file(old) == old
        assert await ext.get_mission_file(old) == old

    assert network.downloads == []
    warnings = [r for r in caplog.records if r.name == "extensions.foothold.extension.Foothold"]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_full_asset_digest_failure_is_unchanged(tmp_path, network, caplog):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    node = FakeNode({old: _mission("v6.7.4")})
    server = FakeServer(missions_dir, node, [old])
    asset_name = "Foothold_AF_Modern_v6.7.5.zip"
    asset = _asset(asset_name, b"unused")
    network.release = _release("v6.7.5", [asset])
    network.errors[asset_name] = ValueError("The Foothold asset does not match the published size and digest.")
    ext = _extension(server)

    with caplog.at_level(logging.WARNING, logger="extensions.foothold.extension"):
        assert await ext.get_mission_file(old) == old
        assert await ext.get_mission_file(old) == old

    assert node.writes == []
    assert server.replaced == []
    warnings = [r for r in caplog.records if r.name == "extensions.foothold.extension.Foothold"]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_files_payload_digest_failure_is_unchanged(tmp_path, network, caplog):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    tag = "v6.7.5"
    placeholder = _mission("v6.7.4", extra={"l10n/DEFAULT/script.lua": b"-- old script\n"})
    _, _, _, _, resource_map, script_old = _files_payload(placeholder, tag, "Afghanistan", "Normal")
    current = _source_mission(tag, "Afghanistan", "Normal", script_old, resource_map)
    envelope_bytes, payload_bytes, _, _, _, _ = _files_payload(current, tag, "Afghanistan", "Normal")
    node = FakeNode({old: current})
    server = FakeServer(missions_dir, node, [old])
    manifest = _asset("foothold-files.json", envelope_bytes)
    package = _asset(f"Foothold-files-{tag}.zip", payload_bytes)
    network.release = _release(tag, [manifest, package, _asset("Foothold_AF_Modern_v6.7.5.zip")])
    network.files[manifest.name] = envelope_bytes
    network.errors[package.name] = ValueError("The Foothold asset does not match the published size and digest.")
    ext = _extension(server)

    with caplog.at_level(logging.WARNING, logger="extensions.foothold.extension"):
        assert await ext.get_mission_file(old) == old
        assert await ext.get_mission_file(old) == old

    assert node.writes == []
    assert server.replaced == []
    warnings = [r for r in caplog.records if r.name == "extensions.foothold.extension.Foothold"]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_write_failure_is_unchanged(tmp_path, network, caplog, monkeypatch):
    from extensions.foothold import extension as foothold_extension

    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    old_bytes = _mission("v6.7.4")
    node = FakeNode({old: old_bytes})
    server = FakeServer(missions_dir, node, [old])
    inner_name, _ = _full_release(network)
    monkeypatch.setattr(foothold_extension, "_write_new",
                        lambda target, data: UploadStatus.WRITE_ERROR)
    ext = _extension(server)

    with caplog.at_level(logging.WARNING, logger="extensions.foothold.extension"):
        assert await ext.get_mission_file(old) == old
        assert await ext.get_mission_file(old) == old

    assert Path(old).read_bytes() == old_bytes
    assert not Path(f"{missions_dir}/{inner_name}").exists()
    assert server.replaced == []
    warnings = [r for r in caplog.records if r.name == "extensions.foothold.extension.Foothold"]
    assert len(warnings) == 1


def test_write_new_removes_a_partial_target_when_the_write_fails(tmp_path, monkeypatch):
    from extensions.foothold import extension as foothold_extension

    target = tmp_path / "Foothold.miz"
    real_open = open

    class FailingHandle:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self._handle.close()

        def write(self, data):
            raise OSError("disk full")

    def failing_open(path, mode="r", *args, **kwargs):
        return FailingHandle(real_open(path, mode, *args, **kwargs))

    monkeypatch.setattr("builtins.open", failing_open)
    with pytest.raises(OSError):
        foothold_extension._write_new(str(target), b"data")
    assert not target.exists()


@pytest.mark.asyncio
async def test_file_exists_race_reuses_a_matching_created_file(tmp_path, network, monkeypatch):
    from extensions.foothold import extension as foothold_extension

    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    node = FakeNode({old: _mission("v6.7.4")})
    server = FakeServer(missions_dir, node, [old])
    inner_name, new_bytes = _full_release(network)

    def race(target, data):
        Path(target).write_bytes(data)
        return UploadStatus.FILE_EXISTS

    monkeypatch.setattr(foothold_extension, "_write_new", race)
    ext = _extension(server)

    assert await ext.get_mission_file(old) == f"{missions_dir}/{inner_name}"
    assert Path(f"{missions_dir}/{inner_name}").read_bytes() == new_bytes
    assert server.replaced == [(1, f"{missions_dir}/{inner_name}")]


@pytest.mark.asyncio
async def test_concurrent_calls_download_and_write_once(tmp_path, network, monkeypatch):
    from extensions.foothold import extension as foothold_extension

    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    node = FakeNode({old: _mission("v6.7.4")})
    server = FakeServer(missions_dir, node, [old])
    inner_name, new_bytes = _full_release(network)
    writes: list[str] = []
    real_write = foothold_extension._write_new

    def counting_write(target, data):
        writes.append(target)
        return real_write(target, data)

    monkeypatch.setattr(foothold_extension, "_write_new", counting_write)
    ext = _extension(server)

    first, second = await asyncio.gather(ext.get_mission_file(old), ext.get_mission_file(old))

    new_path = f"{missions_dir}/{inner_name}"
    assert first == second == new_path
    assert writes == [new_path], "only one local write may happen"
    assert network.downloads == [f"Foothold_AF_Modern_v6.7.5.zip"]
    assert Path(new_path).read_bytes() == new_bytes
    assert Path(old).read_bytes() == _mission("v6.7.4")


# ---------------------------------------------------------------- 8. map table rows

EXPECTED_PREFIXES = {
    "Afghanistan": "Foothold_AF_",
    "Caucasus": "Foothold_CA_",
    "Germany Cold War": "Foothold_GCW_",
    "Iraq": "Foothold_IRAQ_",
    "Kola": "Foothold_Ko_",
    "Persian Gulf": "Foothold_PG_",
    "South Atlantic": "Foothold_SA_",
    "Sinai Extended": "Foothold_SI_extended_",
    "Sinai North": "Foothold_SI_North_",
    "Syria Extended": "Foothold_SY_",
    "Normandy WWII": "WWII_Normandy_Foothold_",
}


def test_map_table_is_exact():
    assert MAP_ASSET_PREFIXES == EXPECTED_PREFIXES


@pytest.mark.asyncio
@pytest.mark.parametrize("map_name,prefix", EXPECTED_PREFIXES.items())
async def test_each_map_row_selects_its_release_asset(tmp_path, network, map_name, prefix):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold {map_name} v6.7.4.miz"
    variant = "WW2" if map_name == "Normandy WWII" else "Normal"
    node = FakeNode({old: _mission("v6.7.4", map_name, variant)})
    server = FakeServer(missions_dir, node, [old])
    asset_name = f"{prefix}Era_v6.7.5.zip"
    inner_name, new_bytes = _full_release(network, map_name=map_name, variant=variant,
                                          asset_name=asset_name)
    ext = _extension(server)

    assert await ext.get_mission_file(old) == f"{missions_dir}/{inner_name}"
    assert node.files[f"{missions_dir}/{inner_name}"] == new_bytes


@pytest.mark.asyncio
async def test_unknown_map_is_rejected_without_network(tmp_path, network, caplog):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Nevada v6.7.4.miz"
    node = FakeNode({old: _mission("v6.7.4", "Nevada")})
    server = FakeServer(missions_dir, node, [old])
    ext = _extension(server)

    with caplog.at_level(logging.WARNING, logger="extensions.foothold.extension"):
        assert await ext.get_mission_file(old) == old
        assert await ext.get_mission_file(old) == old

    assert network.latest_calls == 0
    warnings = [r for r in caplog.records if r.name == "extensions.foothold.extension.Foothold"]
    assert len(warnings) == 1


# ---------------------------------------------------------------- 9. enable, hidden, schema

@pytest.mark.asyncio
async def test_disabled_and_hidden_extension_changes_nothing(tmp_path, network):
    missions_dir = (tmp_path / "Missions").as_posix()
    old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
    node = FakeNode({old: _mission("v6.7.4")})
    server = FakeServer(missions_dir, node, [old])
    ext = _extension(server, {"enabled": False})

    assert ext.hidden is True
    assert ext.enabled is False
    assert await ext.get_mission_file(old) == old
    assert network.latest_calls == 0
    assert node.writes == []


def test_schema_declares_only_enabled_and_accepts_a_nodes_block(tmp_path):
    from ruamel.yaml import YAML
    from pykwalify.core import Core

    extensions_schema = YAML(typ="safe").load(
        (REPO_ROOT / "extensions" / "schemas" / "extensions_schema.yaml").read_text(encoding="utf-8"))
    assert extensions_schema["schema;instance_extensions_schema"]["mapping"]["Foothold"] == {
        "include": "foothold_schema"}
    partial = YAML(typ="safe").load(
        (REPO_ROOT / "extensions" / "foothold" / "schemas" / "foothold_schema.yaml").read_text(encoding="utf-8"))
    assert set(partial["schema;foothold_schema"]["mapping"]) == {"enabled"}

    extension = tmp_path / "ext.py"
    extension.write_text(
        "def unique_port(value, rule_obj, path):\n    return True\n"
        "def dir_exists(value, rule_obj, path):\n    return True\n"
        "def is_node(value, rule_obj, path):\n    return True\n"
        "def str_or_list(value, rule_obj, path):\n    return True\n"
        "def text_or_list(value, rule_obj, path):\n    return True\n",
        encoding="utf-8")
    source = tmp_path / "nodes.yaml"
    source.write_text(
        "Legion:\n"
        "  listen_address: 127.0.0.1\n"
        "  listen_port: 10042\n"
        "  instances:\n"
        "    DCS.server1:\n"
        "      bot_port: 6666\n"
        "      webgui_port: 8086\n"
        "      dcs_port: 10306\n"
        "      extensions:\n"
        "        Foothold:\n"
        "          enabled: true\n",
        encoding="utf-8")
    schema_files = [str(REPO_ROOT / "schemas" / "nodes_schema.yaml")] + sorted(
        str(path) for path in (REPO_ROOT / "extensions").rglob("*_schema.yaml"))
    Core(source_file=str(source), schema_files=schema_files,
         extensions=[str(extension)]).validate()


# ---------------------------------------------------------------- 10. framework paths

class _LoadStub:
    def __init__(self, missions_list: list[str], current: str, new_path: str,
                 status: Status = Status.STOPPED):
        self.log = logging.getLogger("tests.loadm")
        self.settings: dict = {"missionList": list(missions_list), "listStartIndex": 1,
                               "current": 1}
        self.status = status
        self._current = current
        self.new_path = new_path
        self.replaced: list[tuple[int, str]] = []
        self.started: list[str] = []
        self.commands: list[dict] = []
        self.node = types.SimpleNamespace(locals={})

    async def getMissionList(self) -> list[str]:
        return list(self.settings["missionList"])

    def _get_current_mission_file(self) -> str:
        return self._current

    async def replaceMission(self, idx: int, path: str) -> list[str]:
        self.replaced.append((idx, path))
        self.settings["missionList"][idx - 1] = path
        return list(self.settings["missionList"])

    async def apply_mission_changes(self, filename=None, **kwargs):
        missions_list = self.settings["missionList"]
        if filename in missions_list:
            await self.replaceMission(missions_list.index(filename) + 1, self.new_path)
        return self.new_path

    async def start(self) -> bool:
        self.started.append("start")
        self.status = Status.RUNNING
        return True

    async def send_to_dcs_sync(self, message: dict, timeout: int | None = None):
        self.commands.append(message)
        return {"result": 0}

    async def wait_for_status_change(self, *args, **kwargs):
        return None


@pytest.mark.asyncio
async def test_load_mission_non_current_stopped_starts_the_new_filename(tmp_path):
    old = str(tmp_path / "Old.miz")
    other = str(tmp_path / "Other.miz")
    new = str(tmp_path / "New.miz")
    stub = _LoadStub([other, old], current=other, new_path=new, status=Status.STOPPED)

    assert await ServerImpl.loadMission(stub, old, modify_mission=True, use_orig=False) is True
    assert stub.started == ["start"]
    assert stub.settings["missionList"] == [other, new]
    assert stub.settings["listStartIndex"] == 2
    assert stub.replaced == [(2, new)]


@pytest.mark.asyncio
async def test_load_mission_current_stopped_starts_the_new_filename(tmp_path):
    current = str(tmp_path / "Old.miz")
    other = str(tmp_path / "Other.miz")
    new = str(tmp_path / "New.miz")
    stub = _LoadStub([other, current], current=current, new_path=new, status=Status.STOPPED)

    assert await ServerImpl.loadMission(stub, current, modify_mission=True, use_orig=False) is True
    assert stub.started == ["start"]
    assert stub.settings["missionList"][1] == new
    assert stub.settings["listStartIndex"] == 2
    assert stub.replaced == [(2, new)]


@pytest.mark.asyncio
async def test_load_mission_non_current_running_starts_the_new_slot(tmp_path):
    other = str(tmp_path / "Other.miz")
    old = str(tmp_path / "Old.miz")
    new = str(tmp_path / "New.miz")
    stub = _LoadStub([other, old], current=other, new_path=new, status=Status.RUNNING)

    assert await ServerImpl.loadMission(stub, old, modify_mission=True, use_orig=False) is True
    assert stub.settings["missionList"] == [other, new]
    assert stub.commands and stub.commands[0] == {"command": "startMission", "id": 2}
    assert stub.replaced == [(2, new)]


@pytest.mark.asyncio
async def test_load_next_mission_stopped_uses_the_new_slot(tmp_path):
    first = str(tmp_path / "First.miz")
    second = str(tmp_path / "Second.miz")
    new = str(tmp_path / "New.miz")
    stub = _LoadStub([first, second], current=first, new_path=new, status=Status.STOPPED)
    stub.loadMission = lambda *a, **k: ServerImpl.loadMission(stub, *a, **k)
    stub.init_extensions = lambda: None

    assert await ServerImpl.loadNextMission(stub) is True
    assert stub.settings["missionList"][1] == new
    assert stub.started == ["start"]


@pytest.mark.asyncio
@pytest.mark.parametrize("verified,with_original", [(False, False), (True, False), (True, True)])
async def test_apply_mission_changes_updates_the_slot_before_dcs_starts(tmp_path, verified_release, verified, with_original):
    missions_dir = (tmp_path / "Missions").as_posix()
    if verified:
        old = f"{missions_dir}/Syria Night 6.7.5.miz"
        original = archive({**entries("v6.7.5"), "DTC/Player.dtc": b"night"})
        inner_name = "Syria Night 6.7.7.miz"
    else:
        old = f"{missions_dir}/Foothold Afghanistan v6.7.4.miz"
        original = _mission("v6.7.4")
        inner_name, new_bytes = _full_release(verified_release)
    Path(old).parent.mkdir(parents=True, exist_ok=True)
    if with_original:
        backup = Path(old).parent / ".dcssb" / (Path(old).name + ".orig")
        backup.parent.mkdir()
        backup.write_bytes(original)
        live = archive({**entries("v6.7.5"), missionbatch.ROOT + "alarm.ogg": "preset sound"})
    else:
        live = original
    Path(old).write_bytes(live)
    node = DiskNode()

    srv = object.__new__(ServerImpl)
    srv.name = "SRS-1"
    srv._instance = types.SimpleNamespace(home=str(tmp_path))
    srv.node = node
    srv.log = logging.getLogger("tests.startup.foothold")
    srv.locals = {}
    srv._settings = {"missionList": [old], "listStartIndex": 1, "current": 1}
    srv.current_mission = types.SimpleNamespace(filename=old)
    srv._status = Status.LOADING
    srv.is_running = lambda: asyncio.sleep(0, False)
    ext = _extension(srv)
    srv.extensions = {"Foothold": ext}

    with mock.patch.object(serverimpl, "_record_launched_preset", mock.AsyncMock()):
        result = await ServerImpl.apply_mission_changes(srv, use_orig=True)

    new_path = str(tmp_path / "Missions" / inner_name)
    assert result == new_path
    assert srv.settings["missionList"] == [new_path]
    assert srv.settings["listStartIndex"] == 1
    assert node.reads == [] and node.writes == []
    assert Path(old).read_bytes() == live
    if with_original:
        assert backup.read_bytes() == original
        assert (backup.parent / (inner_name + ".orig")).read_bytes() == Path(new_path).read_bytes()
    if verified:
        with zipfile.ZipFile(new_path) as result:
            assert missionbatch.ROOT + "alarm.ogg" not in result.namelist()
            assert result.read("DTC/Player.dtc") == b"night"
            assert result.read(missionbatch.ROOT + missionbatch.MOOSE) == b"v6.7.7"
    else:
        assert Path(new_path).read_bytes() == new_bytes


# ---------------------------------------------------------------- 11. core slot replacement and DSMC

@pytest.mark.asyncio
async def test_dsmc_get_mission_file_returns_the_next_existing_slot(tmp_path):
    from extensions.dsmc.extension import DSMC

    mission_dir = tmp_path / "Missions"
    mission_dir.mkdir()
    for index in range(3):
        (mission_dir / f"DSMC_{index:03d}.miz").write_bytes(b"0")
    first = str(mission_dir / "DSMC_000.miz")
    second = str(mission_dir / "DSMC_001.miz")
    third = str(mission_dir / "DSMC_002.miz")
    last = str(mission_dir / "DSMC_009.miz")
    (mission_dir / "DSMC_009.miz").write_bytes(b"0")

    assert await DSMC.get_mission_file(object(), first) == second
    assert await DSMC.get_mission_file(object(), second) == third
    assert await DSMC.get_mission_file(object(), last) == last
    assert await DSMC.get_mission_file(object(), str(mission_dir / "Training.miz")) == \
        str(mission_dir / "Training.miz")


class _DsmcLoadStub(_LoadStub):
    async def apply_mission_changes(self, filename=None, **kwargs):
        from extensions.dsmc.extension import DSMC
        return await DSMC.get_mission_file(object(), filename)


@pytest.mark.asyncio
async def test_load_mission_non_current_dsmc_slot_moves_to_the_next_slot(tmp_path):
    mission_dir = tmp_path / "Missions"
    mission_dir.mkdir()
    (mission_dir / "DSMC_001.miz").write_bytes(b"1")
    (mission_dir / "DSMC_002.miz").write_bytes(b"2")
    other = str(mission_dir / "Other.miz")
    old = str(mission_dir / "DSMC_001.miz")
    new = str(mission_dir / "DSMC_002.miz")
    stub = _DsmcLoadStub([other, old], current=other, new_path=new, status=Status.STOPPED)

    assert await ServerImpl.loadMission(stub, old, modify_mission=True, use_orig=False) is True
    assert stub.replaced == [(2, new)]
    assert stub.settings["missionList"] == [other, new]
    assert stub.settings["listStartIndex"] == 2
    assert stub.started == ["start"]
