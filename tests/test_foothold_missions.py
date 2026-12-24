"""Foothold mission discovery and Saves target helpers over a fake async node."""

from __future__ import annotations

import enum
import fnmatch
import types
import zipfile
from pathlib import Path

import pytest

from plugins.foothold import missions
from plugins.foothold import configdoc


class _Status(enum.Enum):
    OK = "OK"
    FILE_EXISTS = "FILE_EXISTS"
    WRITE_ERROR = "WRITE_ERROR"


class FakeNode:
    """In-memory node API: read/list/write over a path -> bytes dict."""

    def __init__(self, files: dict[str, bytes] | None = None, name: str = "dcs-01"):
        self.files: dict[str, bytes] = dict(files or {})
        self.name = name
        self.reads = 0
        self.writes: list[str] = []
        self.created_dirs: list[str] = []

    async def read_file(self, path: str) -> bytes:
        self.reads += 1
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    async def list_directory(self, path: str, *, pattern="*", order=None, is_dir=False,
                             ignore=None, traverse=False):
        patterns = [pattern] if isinstance(pattern, str) else list(pattern)
        ignored = set(ignore or [])
        base = path.rstrip("/\\")
        found: list[str] = []
        for key in self.files:
            if not key.startswith(base + "/"):
                continue
            rel = key[len(base) + 1:]
            if not traverse and "/" in rel:
                continue
            parts = rel.split("/")
            if any(part in ignored for part in parts):
                continue
            if any(fnmatch.fnmatch(parts[-1], pat) for pat in patterns):
                found.append(key)
        return base, sorted(found)

    async def list_files(self, path: str, *, pattern="*"):
        patterns = [pattern] if isinstance(pattern, str) else list(pattern)
        base = path.rstrip("/\\")
        rows = []
        for key, data in self.files.items():
            if not key.startswith(base + "/"):
                continue
            rel = key[len(base) + 1:]
            if "/" in rel:
                continue
            if any(fnmatch.fnmatch(rel, pat) for pat in patterns):
                rows.append((key, len(data), 0.0))
        return sorted(rows, key=lambda row: (-row[2], row[0]))

    async def create_directory(self, path: str):
        self.created_dirs.append(path)

    async def remove_file(self, path: str):
        self.files.pop(path, None)

    async def write_file(self, target: str, source, overwrite: bool = False):
        data = Path(source).read_bytes()
        if target in self.files and not overwrite:
            return _Status.FILE_EXISTS
        self.files[target] = data
        self.writes.append(target)
        return _Status.OK


class FakeServer:
    def __init__(self, missions_dir: str, node: FakeNode, current: str | None = None,
                 name: str = "Syria '82"):
        self._missions_dir = missions_dir
        self.node = node
        self.name = name
        self.locals = {}
        home = missions_dir.rstrip("/\\")
        if home.endswith("Missions"):
            home = home[:-len("Missions")].rstrip("/\\")
        self.instance = types.SimpleNamespace(name="DCS", home=home)
        self.current_mission = types.SimpleNamespace(filename=current) if current else None

    async def get_missions_dir(self) -> str:
        return self._missions_dir


def _config(release: str = "v6.7.2", version: str = "v6.7.2", theater: str = "Afghanistan") -> bytes:
    text = (
        f"-- Foothold release: {release}\r\n"
        f"-- Foothold mission version: {version}\r\n"
        f"-- Foothold map: {theater}\r\n"
        "\r\n"
        "PvP = false\r\n"
    )
    return text.encode("utf-8")


def _make_miz(tmp_path: Path, filename: str, entries: dict[str, bytes]) -> bytes:
    path = tmp_path / "built" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path.read_bytes()


@pytest.fixture(autouse=True)
def _fresh_cache():
    missions.clear_cache()
    yield
    missions.clear_cache()


@pytest.mark.asyncio
async def test_lists_only_foothold_missions_and_parses_stamps(tmp_path):
    missions_dir = (tmp_path / "Missions").as_posix()
    foothold = _make_miz(tmp_path, "Foothold Afghanistan v6.7.2.miz", {
        "l10n/DEFAULT/Foothold Config.lua": _config(),
        "mission": b"payload",
    })
    ww2 = _make_miz(tmp_path, "Foothold Normandy v6.7.2.miz", {
        "l10n/DEFAULT/Foothold Config WW2.lua": _config(theater="Normandy"),
    })
    no_config = _make_miz(tmp_path, "Training.miz", {"mission": b"payload"})
    other_config = _make_miz(tmp_path, "Other.miz", {
        "l10n/DEFAULT/Some Config.lua": _config(),
    })
    no_stamps = _make_miz(tmp_path, "NoStamps.miz", {
        "l10n/DEFAULT/Foothold Config.lua": b"PvP = false\n",
    })
    partial_stamps = _make_miz(tmp_path, "Partial.miz", {
        "l10n/DEFAULT/Foothold Config.lua": b"-- Foothold release: v1.0\nPvP = false\n",
    })
    bad_zip = b"not a zip archive"
    node = FakeNode({
        f"{missions_dir}/Foothold Afghanistan v6.7.2.miz": foothold,
        f"{missions_dir}/Foothold Normandy v6.7.2.miz": ww2,
        f"{missions_dir}/Training.miz": no_config,
        f"{missions_dir}/Other.miz": other_config,
        f"{missions_dir}/NoStamps.miz": no_stamps,
        f"{missions_dir}/Partial.miz": partial_stamps,
        f"{missions_dir}/Broken.miz": bad_zip,
    })
    server = FakeServer(missions_dir, node)

    found = await missions.list_foothold_missions(server)

    assert [item.name for item in found] == [
        "Foothold Afghanistan v6.7.2.miz",
        "Foothold Normandy v6.7.2.miz",
    ]
    afghan = found[0]
    assert afghan.release == "v6.7.2"
    assert afghan.mission_version == "v6.7.2"
    assert afghan.map == "Afghanistan"
    assert afghan.config_entry == "l10n/DEFAULT/Foothold Config.lua"
    assert afghan.relative_path == "Foothold Afghanistan v6.7.2.miz"
    assert afghan.path == f"{missions_dir}/Foothold Afghanistan v6.7.2.miz"
    assert found[1].config_entry == "l10n/DEFAULT/Foothold Config WW2.lua"
    assert found[1].map == "Normandy"
    assert all(item.active is False for item in found)
    assert all(item.saves_present is False for item in found)


@pytest.mark.asyncio
async def test_active_mission_flag_uses_current_mission_filename(tmp_path):
    missions_dir = (tmp_path / "Missions").as_posix()
    node = FakeNode({
        f"{missions_dir}/A.miz": _make_miz(tmp_path, "A.miz",
                                           {"l10n/DEFAULT/Foothold Config.lua": _config()}),
        f"{missions_dir}/B.miz": _make_miz(tmp_path, "B.miz",
                                           {"l10n/DEFAULT/Foothold Config.lua": _config(theater="Caucasus")}),
    })
    active = f"{missions_dir}/.dcssb/A.miz"
    server = FakeServer(missions_dir, node, current=active)

    found = await missions.list_foothold_missions(server)

    by_name = {item.name: item for item in found}
    assert by_name["A.miz"].active is True
    assert by_name["B.miz"].active is False

    server.current_mission = None
    found = await missions.list_foothold_missions(server)
    assert all(item.active is False for item in found)


@pytest.mark.asyncio
async def test_saves_path_ww2_and_normal(tmp_path):
    missions_dir = (tmp_path / "Missions").as_posix()
    node = FakeNode({
        f"{missions_dir}/Normandy.miz": _make_miz(tmp_path, "Normandy.miz", {
            "l10n/DEFAULT/Foothold Config WW2.lua": _config(theater="Normandy"),
        }),
        f"{missions_dir}/Caucasus.miz": _make_miz(tmp_path, "Caucasus.miz", {
            "l10n/DEFAULT/Foothold Config.lua": _config(theater="Caucasus"),
        }),
    })
    server = FakeServer(missions_dir, node)
    found = await missions.list_foothold_missions(server)
    by_name = {item.name: item for item in found}

    assert await missions.saves_path(server, by_name["Normandy.miz"]) == (
        f"{missions_dir}/Saves/Foothold Config WW2.lua")
    assert await missions.saves_path(server, by_name["Caucasus.miz"]) == (
        f"{missions_dir}/Saves/Foothold Config.lua")


@pytest.mark.asyncio
async def test_saves_path_preserves_windows_separators(tmp_path):
    node = FakeNode()
    server = FakeServer("C:\\Users\\frank\\Saved Games\\DCS\\Missions", node)
    info = missions.MissionInfo(
        name="Foothold Normandy v6.7.2.miz",
        path="C:\\Users\\frank\\Saved Games\\DCS\\Missions\\Foothold Normandy v6.7.2.miz",
        relative_path="Foothold Normandy v6.7.2.miz",
        config_entry="l10n/DEFAULT/Foothold Config WW2.lua",
        release="v6.7.2",
        mission_version="v6.7.2",
        map="Normandy",
        active=True,
        saves_present=False,
    )
    assert await missions.saves_path(server, info) == (
        "C:\\Users\\frank\\Saved Games\\DCS\\Missions\\Saves\\Foothold Config WW2.lua")


@pytest.mark.asyncio
async def test_missing_vs_present_saves_and_read_target(tmp_path):
    missions_dir = (tmp_path / "Missions").as_posix()
    config_text = _config().decode("utf-8")
    miz_path = f"{missions_dir}/Afghanistan.miz"
    miz_bytes = _make_miz(tmp_path, "Afghanistan.miz", {
        "l10n/DEFAULT/Foothold Config.lua": _config(),
    })
    saves_path = f"{missions_dir}/Saves/Foothold Config.lua"
    node = FakeNode({miz_path: miz_bytes})
    server = FakeServer(missions_dir, node)

    found = await missions.list_foothold_missions(server)
    assert found[0].saves_present is False

    target = await missions.read_target(server, found[0])
    assert target.present is False
    assert target.path == saves_path
    assert target.text == config_text
    assert target.config_entry == "l10n/DEFAULT/Foothold Config.lua"
    assert node.files[miz_path] == miz_bytes

    saved_text = "-- Foothold release: v6.7.2\r\nPvP = true\r\n"
    node.files[saves_path] = saved_text.encode("utf-8")
    found = await missions.list_foothold_missions(server)
    assert found[0].saves_present is True
    target = await missions.read_target(server, found[0])
    assert target.present is True
    assert target.text == saved_text
    assert target.config_entry is None


@pytest.mark.asyncio
async def test_write_target_creates_backup_and_leaves_miz_unchanged(tmp_path):
    missions_dir = (tmp_path / "Missions").as_posix()
    miz_path = f"{missions_dir}/Afghanistan.miz"
    miz_bytes = _make_miz(tmp_path, "Afghanistan.miz", {
        "l10n/DEFAULT/Foothold Config.lua": _config(),
    })
    saves_path = f"{missions_dir}/Saves/Foothold Config.lua"
    old_text = "-- Foothold release: v6.7.2\r\nPvP = false\r\n"
    node = FakeNode({
        miz_path: miz_bytes,
        saves_path: old_text.encode("utf-8"),
    })
    server = FakeServer(missions_dir, node)
    found = await missions.list_foothold_missions(server)
    new_text = "-- Foothold release: v6.7.2\r\nPvP = true\r\n"

    result = await missions.write_target(server, found[0], new_text)

    assert result.ok is True
    assert result.status == "ok"
    assert result.path == saves_path
    assert result.backup == saves_path + ".bak"
    assert node.files[saves_path] == new_text.encode("utf-8")
    assert node.files[saves_path + ".bak"] == old_text.encode("utf-8")
    assert node.files[miz_path] == miz_bytes
    assert set(node.writes) == {saves_path + ".bak", saves_path}


@pytest.mark.asyncio
async def test_write_target_without_existing_saves_makes_no_backup(tmp_path):
    missions_dir = (tmp_path / "Missions").as_posix()
    miz_path = f"{missions_dir}/Afghanistan.miz"
    node = FakeNode({
        miz_path: _make_miz(tmp_path, "Afghanistan.miz", {
            "l10n/DEFAULT/Foothold Config.lua": _config(),
        }),
    })
    server = FakeServer(missions_dir, node)
    found = await missions.list_foothold_missions(server)
    saves_path = f"{missions_dir}/Saves/Foothold Config.lua"

    result = await missions.write_target(server, found[0], "PvP = true\n")

    assert result.ok is True
    assert result.backup is None
    assert saves_path in node.files
    assert saves_path + ".bak" not in node.files
    assert miz_path not in node.writes


@pytest.mark.asyncio
async def test_validation_refusal_writes_nothing(tmp_path):
    missions_dir = (tmp_path / "Missions").as_posix()
    miz_path = f"{missions_dir}/Afghanistan.miz"
    miz_bytes = _make_miz(tmp_path, "Afghanistan.miz", {
        "l10n/DEFAULT/Foothold Config.lua": _config(),
    })
    saves_path = f"{missions_dir}/Saves/Foothold Config.lua"
    old_bytes = b"PvP = false\n"
    node = FakeNode({miz_path: miz_bytes, saves_path: old_bytes})
    server = FakeServer(missions_dir, node)
    found = await missions.list_foothold_missions(server)
    writes_before = list(node.writes)

    result = await missions.write_target(server, found[0], "PvP = = true\n")

    assert result.ok is False
    assert result.status == "invalid"
    assert result.error
    assert node.files[saves_path] == old_bytes
    assert node.writes == writes_before
    assert node.files[miz_path] == miz_bytes


def test_validate_text_wraps_configdoc_syntax():
    assert missions.validate_text("PvP = false\n").ok is True
    bad = missions.validate_text("PvP = = false\n")
    assert bad.ok is False
    assert bad.error


@pytest.mark.asyncio
async def test_parsed_missions_are_cached_and_cleared(tmp_path):
    missions_dir = (tmp_path / "Missions").as_posix()
    node = FakeNode({
        f"{missions_dir}/A.miz": _make_miz(tmp_path, "A.miz", {
            "l10n/DEFAULT/Foothold Config.lua": _config(),
        }),
    })
    server = FakeServer(missions_dir, node)

    first = await missions.list_foothold_missions(server)
    second = await missions.list_foothold_missions(server)
    assert len(first) == len(second) == 1
    assert node.reads == 1

    missions.clear_cache()
    third = await missions.list_foothold_missions(server)
    assert len(third) == 1
    assert node.reads == 2


class _SavesProbeNode(FakeNode):
    def __init__(self, files, error, **kwargs):
        super().__init__(files, **kwargs)
        self.error = error

    async def list_directory(self, path, *, pattern="*", order=None, is_dir=False,
                             ignore=None, traverse=False):
        if "/saves" in path.replace("\\", "/").casefold():
            raise self.error
        return await super().list_directory(path, pattern=pattern, order=order, is_dir=is_dir,
                                            ignore=ignore, traverse=traverse)


@pytest.mark.asyncio
async def test_saves_probe_propagates_a_node_failure_but_keeps_a_missing_dir_absent(tmp_path):
    missions_dir = (tmp_path / "Missions").as_posix()
    miz_path = f"{missions_dir}/Afghanistan.miz"
    miz = _make_miz(tmp_path, "Afghanistan.miz", {
        "l10n/DEFAULT/Foothold Config.lua": _config(),
    })
    node = _SavesProbeNode({miz_path: miz}, FileNotFoundError("missing Saves"))
    server = FakeServer(missions_dir, node)

    found = await missions.list_foothold_missions(server)
    assert len(found) == 1 and found[0].saves_present is False

    node.error = OSError("node unreachable")
    with pytest.raises(OSError):
        await missions.list_foothold_missions(server)
