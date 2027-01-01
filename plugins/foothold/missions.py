"""Mission discovery and the external Saves config target for the Foothold plugin.

Async helpers over the server's node API only (no web imports, no service registry). A Foothold
campaign is a ``.miz`` with an embedded Normal or WW2 Foothold Config. Release stamps
are read from the Config. For older packages the mission theatre provides the map.

Cost: every uncached ``list_foothold_missions`` reads each ``.miz`` whole through the node (the
embedded Config alone is 163 244 bytes in the v6.7.2 sample; the transfer is the whole archive).
Parsed mission metadata is cached per ``(node, server, path)`` for :data:`CACHE_TTL` seconds with
at most :data:`CACHE_MAX` entries, so one page render reads each mission once. The per-request
flags (``active``, ``saves_present``) are computed fresh from the server object and a cheap
``list_directory`` probe. :func:`clear_cache` drops the cache.
"""

from __future__ import annotations

import asyncio
import glob
import io
import json
import logging
import os
import posixpath
import re
import secrets
import tempfile
import time
import zipfile
import zlib
from collections.abc import Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from weakref import WeakValueDictionary

import psycopg

from . import configdoc, configimport, filesupdate, missionoptions, missionweather, releases

log = logging.getLogger(__name__)

__all__ = [
    "CACHE_TTL",
    "CACHE_MAX",
    "WW2_MAPS",
    "MissionInfo",
    "TargetText",
    "WriteResult",
    "list_foothold_missions",
    "update_source",
    "find_mission",
    "saves_path",
    "read_target",
    "read_mission_defaults",
    "read_saves",
    "list_presets",
    "read_preset",
    "save_preset",
    "remove_preset",
    "MissionDownload",
    "download_filename",
    "review_download",
    "review_upload",
    "record_upload",
    "proposed_config",
    "install_download",
    "install_mission",
    "install_files_copy",
    "parse_mission_bytes",
    "mission_from_release_zip",
    "write_target",
    "validate_text",
    "clear_cache",
]

#: Parsed mission metadata lifetime in seconds (matches the node directory cache).
CACHE_TTL = 60.0
#: Upper bound on cached parsed missions; the oldest entry is evicted first.
CACHE_MAX = 256
#: The Config's own rule: ``local ww2Maps = { Normandy = true }``.
WW2_MAPS = frozenset({"normandy", "normandy wwii"})
CONFIG_NORMAL = "Foothold Config.lua"
CONFIG_WW2 = "Foothold Config WW2.lua"
CONFIG_FILES = {"Normal": CONFIG_NORMAL, "WW2": CONFIG_WW2}
SAVES_SUBDIR = "Saves"

_CONFIG_ENTRIES = {
    f"l10n/default/{filename.casefold()}": filename for filename in (CONFIG_NORMAL, CONFIG_WW2)
}
_THEATRE_LINE = re.compile(rb'^[ \t]*\["theatre"\][ \t]*=[ \t]*"([A-Za-z0-9 _-]+)"[ \t]*,')
_THEATRE_LABELS = {"Falklands": "South Atlantic", "Normandy": "Normandy WWII",
                   "PersianGulf": "Persian Gulf"}
_REQUIRED_STAMPS = ("release", "mission_version", "map")
_PRESET_WRITE_LOCK = asyncio.Lock()
_CONFIG_WRITE_LOCKS: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
_CACHE: dict[tuple, tuple[float, object]] = {}
# One set of identifiers per Saves file, tied to the exact bytes that were written.
_CONFIG_ADDITIONS: dict[tuple, tuple[str, dict]] = {}
_badge_session_start = 0.0
_badge_instances: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class MissionInfo:
    """One Foothold campaign found in a server's Missions folder."""

    name: str
    path: str
    relative_path: str
    config_entry: str
    release: str
    mission_version: str
    map: str
    active: bool
    saves_present: bool


@dataclass(frozen=True)
class ConfigTarget:
    """An instance Config with no dependency on a mission archive."""
    variant: str

    @property
    def filename(self) -> str:
        return CONFIG_FILES[self.variant]


@dataclass(frozen=True)
class TargetText:
    """Text of the Saves config, or the mission's embedded Config as a seed."""

    path: str
    text: str
    present: bool
    config_entry: str | None = None
    revision: str | None = None


@dataclass(frozen=True)
class WriteResult:
    """Outcome of :func:`write_target`.

    ``status`` is one of ``"ok"``, ``"invalid"`` (syntax refused before any write),
    ``"write_failed"`` (the node refused the Saves write).
    """

    ok: bool
    path: str
    status: str
    backup: str | None = None
    error: str | None = None
    created: bool = False


@dataclass(frozen=True)
class _ParsedMission:
    config_entry: str
    release: str
    mission_version: str
    map: str


def clear_cache() -> None:
    """Drop every cached parsed mission."""
    _CACHE.clear()


def validate_text(text: str):
    """Lua 5.1 syntax check of a Foothold Config text, as :class:`configdoc.SyntaxResult`."""
    return configdoc.check_syntax(text)


def _cache_get(key: tuple) -> tuple[bool, object]:
    entry = _CACHE.get(key)
    if entry is None:
        return False, None
    expires, value = entry
    if time.monotonic() >= expires:
        _CACHE.pop(key, None)
        return False, None
    return True, value


def _cache_put(key: tuple, value: object) -> None:
    now = time.monotonic()
    for stale in [k for k, (expires, _) in _CACHE.items() if expires <= now]:
        _CACHE.pop(stale, None)
    while len(_CACHE) >= CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[key] = (now + CACHE_TTL, value)


def _posix(path: str) -> str:
    return str(path).replace("\\", "/")


def _join(base: str, *parts: str) -> str:
    sep = "\\" if "\\" in base and "/" not in base else "/"
    trimmed = base.rstrip("/\\")
    return sep.join([trimmed, *parts])


def _relative(path: str, base: str) -> str:
    try:
        return posixpath.relpath(_posix(path), _posix(base))
    except ValueError:
        return posixpath.basename(_posix(path))


def _logical_key(path: str) -> str:
    text = _posix(path)
    if text.endswith(".orig"):
        text = text[:-5]
    parts = [part for part in text.split("/") if part not in ("", ".dcssb")]
    return posixpath.normpath("/".join(parts)).casefold()


def _decode_text(raw: bytes) -> str:
    return raw.decode("utf-8-sig")


def _mission_theatre(archive: zipfile.ZipFile) -> str:
    try:
        with archive.open("mission") as mission_file:
            theatres = [match[1].decode("ascii") for line in mission_file
                        if (match := _THEATRE_LINE.match(line))]
    except KeyError:
        return ""
    return theatres[0] if len(theatres) == 1 else ""


def _pick_config_entry(archive: zipfile.ZipFile) -> tuple[str | None, str]:
    candidates = [name for name in archive.namelist() if _posix(name).casefold() in _CONFIG_ENTRIES]
    if len(candidates) <= 1:
        return (candidates[0] if candidates else None), ""

    # A Normandy archive can carry both Configs. The theatre controls which one the mission loads.
    theatre = _mission_theatre(archive)
    if not theatre:
        return None, ""
    wanted = CONFIG_WW2 if theatre.casefold() in WW2_MAPS else CONFIG_NORMAL
    matching = [name for name in candidates if _CONFIG_ENTRIES[_posix(name).casefold()] == wanted]
    return (matching[0] if len(matching) == 1 else None), theatre


def _parse_mission_bytes(data: bytes) -> _ParsedMission | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entry, theatre = _pick_config_entry(archive)
            if entry is None:
                return None
            doc = configdoc.parse(_decode_text(archive.read(entry)))
            values = {
                name: doc.stamps[name].value.strip() if name in doc.stamps else ""
                for name in _REQUIRED_STAMPS
            }
            if not all(values.values()):
                needs_signature = not any(values.values()) and "FootholdConfigLoaded" not in doc
                if needs_signature and (
                        "FootholdConfigLoadedOk" not in doc
                        or doc.setting("FootholdConfigLoadedOk").value is not True
                        or not archive.getinfo("l10n/DEFAULT/zoneCommanderv2.lua").file_size):
                    return None
                if not values["map"]:
                    theatre = theatre or _mission_theatre(archive)
                    if not theatre and not needs_signature:
                        return None
                    values["map"] = _THEATRE_LABELS.get(theatre, theatre)
    except (zipfile.BadZipFile, OSError, KeyError, RuntimeError, ValueError):
        return None
    return _ParsedMission(entry, values["release"], values["mission_version"], values["map"])


def parse_mission_bytes(data: bytes) -> _ParsedMission | None:
    """Parse the Foothold release stamps from raw ``.miz`` bytes, or ``None``."""
    return _parse_mission_bytes(data)


def _cache_key(server, path: str) -> tuple:
    node = getattr(server, "node", None)
    return (
        getattr(node, "name", None),
        getattr(server, "name", None),
        _posix(path),
    )


async def _parsed_mission(server, path: str) -> _ParsedMission | None:
    key = _cache_key(server, path)
    hit, value = _cache_get(key)
    if hit:
        return value  # type: ignore[return-value]
    try:
        data = await server.node.read_file(path)
    except FileNotFoundError:
        _cache_put(key, None)
        return None
    if not isinstance(data, (bytes, bytearray)):
        _cache_put(key, None)
        return None
    parsed = _parse_mission_bytes(bytes(data))
    _cache_put(key, parsed)
    return parsed


def _saves_filename(config_entry: str, map_name: str) -> str:
    filename = _CONFIG_ENTRIES.get(_posix(config_entry).casefold())
    if filename is not None:
        return filename
    return CONFIG_WW2 if map_name.strip().casefold() in WW2_MAPS else CONFIG_NORMAL


def _instance_saves_dir(server) -> str:
    return _join(server.instance.home, "Missions", SAVES_SUBDIR)


def config_variant(entry: str, map_name: str = "") -> str:
    return "WW2" if _saves_filename(entry, map_name) == CONFIG_WW2 else "Normal"


async def list_configs(server) -> set[str]:
    """One non-recursive instance lookup. Never walk the mission tree to open a Config."""
    try:
        _, files = await server.node.list_directory(_instance_saves_dir(server), pattern=list(CONFIG_FILES.values()))
    except FileNotFoundError:
        return set()
    found = {posixpath.basename(_posix(path)).casefold() for path in files}
    return {variant for variant, name in CONFIG_FILES.items() if name.casefold() in found}


async def _saves_exists(node, saves_dir: str, filename: str) -> bool:
    try:
        _, files = await node.list_directory(saves_dir, pattern=filename)
    except FileNotFoundError:
        return False
    for path in files:
        if posixpath.basename(_posix(path)).casefold() == filename.casefold():
            return True
    return False


async def _active_mission_file(server) -> str | None:
    if hasattr(server, "current_mission"):
        mission = getattr(server, "current_mission")
        if mission is None:
            return None
        return getattr(mission, "filename", None)
    getter = getattr(server, "get_current_mission_file", None)
    if getter is None:
        return None
    return await getter()


async def update_source(server, path: str, *, listings: dict | None = None) -> str:
    """Resolve the pre-preset mission without creating a backup or reading another node's disk."""
    if not getattr(server, "is_remote", False):
        from core import utils
        return await asyncio.to_thread(utils.get_orig_file, path, create_file=False) or path

    # get_orig_file checks the local filesystem. Ask the owning agent for the same sibling.
    # Share a listing per folder during discovery only. Review and creation always check afresh.
    directory, name = posixpath.split(_posix(path))
    backup = posixpath.join(directory, ".dcssb", name + ".orig")
    if listings is None:
        found = await server.node.list_files(directory, pattern=f".dcssb/{glob.escape(name)}.orig")
        return backup if found else path
    if directory not in listings:
        found = await server.node.list_files(directory, pattern=".dcssb/*.orig")
        listings[directory] = {_posix(entry[0]) for entry in found}
    return backup if backup in listings[directory] else path


async def list_foothold_missions(server) -> list[MissionInfo]:
    """Every Foothold campaign ``.miz`` in *server*'s Missions folder, with its live flags."""
    return await _list_missions(server, for_update=False)


async def _list_missions(server, *, for_update: bool) -> list[MissionInfo]:
    base_dir = await server.get_missions_dir()
    ignore = [".dcssb"]
    locals_ = getattr(server, "locals", None) or {}
    if isinstance(locals_, Mapping) and locals_.get("ignore_dirs"):
        ignore.extend(list(locals_["ignore_dirs"]))
    _, files = await server.node.list_directory(base_dir, pattern="*.miz", traverse=True,
                                                ignore=ignore)
    saves_dir = _instance_saves_dir(server)
    active_file = await _active_mission_file(server)
    active_key = _logical_key(active_file) if active_file else None
    probes: dict[str, bool] = {}
    originals = {} if for_update else None
    missions: list[MissionInfo] = []
    for path in files:
        if not str(path).casefold().endswith(".miz"):
            continue
        source = await update_source(server, path, listings=originals) if for_update else path
        parsed = await _parsed_mission(server, source)
        if parsed is None:
            continue
        saves_file = _saves_filename(parsed.config_entry, parsed.map)
        if saves_file not in probes:
            probes[saves_file] = await _saves_exists(server.node, saves_dir, saves_file)
        missions.append(MissionInfo(
            name=posixpath.basename(_posix(path)),
            path=str(path),
            relative_path=_relative(path, base_dir),
            config_entry=parsed.config_entry,
            release=parsed.release,
            mission_version=parsed.mission_version,
            map=parsed.map,
            active=active_key is not None and _logical_key(path) == active_key,
            saves_present=probes[saves_file],
        ))
    missions.sort(key=lambda item: (item.name.casefold(), item.relative_path.casefold()))
    return missions


def _mission_from_mapping(mapping: Mapping) -> MissionInfo:
    return MissionInfo(
        name=str(mapping.get("name", "")),
        path=str(mapping.get("path", "")),
        relative_path=str(mapping.get("relative_path", "")),
        config_entry=str(mapping.get("config_entry", "")),
        release=str(mapping.get("release", "")),
        mission_version=str(mapping.get("mission_version", "")),
        map=str(mapping.get("map", "")),
        active=bool(mapping.get("active", False)),
        saves_present=bool(mapping.get("saves_present", False)),
    )


def find_mission(items: Iterable[MissionInfo], ref: str) -> MissionInfo | None:
    wanted = _posix(ref).strip().casefold()
    if not wanted:
        return None

    exact = []
    aliases = []
    for item in items:
        if wanted in {_posix(item.relative_path).casefold(), _posix(item.path).casefold()}:
            exact.append(item)
        elif "/" not in wanted:
            name = item.name.casefold()
            if wanted in {name, name.removesuffix(".miz")}:
                aliases.append(item)
    matches = exact or aliases
    return matches[0] if len(matches) == 1 else None


async def _resolve_mission(server, mission) -> MissionInfo:
    if isinstance(mission, MissionInfo):
        return mission
    if isinstance(mission, Mapping):
        return _mission_from_mapping(mission)
    if isinstance(mission, str):
        selected = find_mission(await list_foothold_missions(server), mission)
        if selected is not None:
            return selected
        raise LookupError(f"Foothold mission '{mission}' was not found or is ambiguous on server "
                          f"'{getattr(server, 'name', '?')}'.")
    raise TypeError(f"Unsupported mission reference: {type(mission).__name__}")


async def saves_path(server, mission) -> str:
    """The instance's Saves config path this mission reads."""
    if isinstance(mission, ConfigTarget):
        return _join(_instance_saves_dir(server), mission.filename)
    info = await _resolve_mission(server, mission)
    filename = _saves_filename(info.config_entry, info.map)
    return _join(_instance_saves_dir(server), filename)


def _extract_embedded(data: bytes, preferred: str | None) -> tuple[str, str]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entry = preferred if preferred else _pick_config_entry(archive)[0]
            if entry is None or archive.namelist().count(entry) != 1:
                raise FileNotFoundError("the mission no longer carries the selected Foothold Config entry")
            return entry, _decode_text(archive.read(entry))
    except zipfile.BadZipFile as ex:
        raise ValueError(f"mission archive is not a valid .miz: {ex}") from ex


async def read_mission_defaults(server, mission: MissionInfo) -> tuple[str, str, str]:
    """The selected Config entry, text and revision read directly from the mission."""
    data = await server.node.read_file(mission.path)
    entry, text = _extract_embedded(bytes(data), mission.config_entry)
    return entry, text, sha256(text.encode("utf-8")).hexdigest()


async def _read_text_file(node, path: str) -> TargetText:
    try:
        raw = await node.read_file(path)
    except FileNotFoundError:
        raw = None
    if raw is None:
        return TargetText(path=path, text="", present=False)
    data = bytes(raw) if isinstance(raw, (bytes, bytearray)) else bytes(str(raw), "utf-8")
    return TargetText(path=path, text=_decode_text(data), present=True, revision=sha256(data).hexdigest())


async def read_saves(server, mission) -> TargetText:
    """Read only the instance's actual Saves Config and report if it is absent."""
    if _badge_session_start and getattr(server, "is_remote", False):
        # Agents can register after the bot has finished loading plugins.
        await _reset_badges(server, late=True)
    return await _read_text_file(server.node, await saves_path(server, mission))


async def read_target(server, mission) -> TargetText:
    """The Saves text when present, else the mission's embedded Config text as a seed."""
    if isinstance(mission, ConfigTarget):
        return await read_saves(server, mission)
    info = await _resolve_mission(server, mission)
    target = await read_saves(server, info)
    if target.present:
        return target
    entry, text, _ = await read_mission_defaults(server, info)
    return TargetText(path=target.path, text=text, present=False, config_entry=entry)


def _preset_directory(server, mission: MissionInfo | ConfigTarget) -> str:
    variant = mission.variant if isinstance(mission, ConfigTarget) else config_variant(mission.config_entry, mission.map)
    return _join(_instance_saves_dir(server), "Foothold Presets", variant)


def _preset_name(name: str) -> str:
    name = name.strip()
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,47}", name)
            or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", name)):
        raise ValueError("Choose a preset name of up to 48 letters, numbers, spaces, hyphens or underscores.")
    return name


async def list_presets(server, mission: MissionInfo) -> list[str]:
    path = _preset_directory(server, mission)
    rows = await server.node.list_files(path, pattern="*.lua")
    names = []
    for filename, _, _ in rows:
        try:
            names.append(_preset_name(posixpath.basename(_posix(filename)).removesuffix(".lua")))
        except ValueError:
            continue
    return sorted(names, key=str.casefold)


async def read_preset(server, mission: MissionInfo, name: str) -> TargetText:
    return await _read_text_file(server.node, _join(_preset_directory(server, mission),
                                                   _preset_name(name) + ".lua"))


async def save_preset(server, mission: MissionInfo, name: str, target: TargetText) -> WriteResult:
    preset = _preset_name(name)
    directory = _preset_directory(server, mission)
    path = _join(directory, preset + ".lua")
    async with _PRESET_WRITE_LOCK:
        existing = await list_presets(server, mission)
        if preset.casefold() in {item.casefold() for item in existing}:
            return WriteResult(ok=False, path=path, status="already_present", error="A preset with that name already exists.")
        if len(existing) >= 3:
            return WriteResult(ok=False, path=path, status="limit", error="This Config already has three presets.")
        await server.node.create_directory(directory)
        status = await _write_bytes(server.node, path, target.text.encode("utf-8"), overwrite=False)
    return WriteResult(ok=_upload_ok(status), path=path, status=_status_label(status))


async def remove_preset(server, preset: TargetText) -> None:
    await server.node.remove_file(glob.escape(preset.path))


def _upload_ok(status) -> bool:
    name = getattr(status, "name", None)
    if name is not None:
        return name == "OK"
    return status is True or str(status) == "OK"


def _status_label(status) -> str:
    return getattr(status, "name", None) or str(status)


def _write_temp_file(data: bytes, suffix: str) -> str:
    fd, tmp = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return tmp


async def _write_bytes(node, target: str, data: bytes, *, overwrite: bool, suffix: str = ".lua"):
    tmp = await asyncio.to_thread(_write_temp_file, data, suffix)
    try:
        return await node.write_file(target, tmp, overwrite=overwrite)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def mission_from_release_zip(data: bytes, release: str, *, max_bytes: int) -> tuple[str, bytes]:
    """Accept the one release-tagged Foothold mission carried by an admitted map ZIP."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = [item for item in archive.infolist() if item.filename.lower().endswith(".miz")]
            if len(members) != 1 or not 0 < members[0].file_size <= max_bytes:
                raise ValueError("The release ZIP must carry one Foothold mission within the size limit.")
            name = posixpath.basename(_posix(members[0].filename))
            mission = archive.read(members[0])
    except (zipfile.BadZipFile, RuntimeError) as error:
        raise ValueError("The release ZIP could not be read.") from error
    parsed = _parse_mission_bytes(mission)
    if not _safe_mission_name(name) or parsed is None or parsed.release.removeprefix("v") != release.removeprefix("v"):
        raise ValueError("The mission inside the ZIP does not identify this Foothold release.")
    return name, mission


def _safe_mission_name(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. ()-]{0,185}\.miz", name, re.IGNORECASE))


@dataclass(frozen=True)
class MissionDownload:
    name: str
    data: bytes
    directory: str
    entry: str
    defaults: str
    current: TargetText
    era: str
    exists: bool
    revision: str
    options: missionoptions.Block | None = None


# Match the Manager's WeatherExportNames.BaseParts, including the Normandy prefix.
_ERA_AND_LANGUAGE = re.compile(
    r"(^|[_\s-]+)(?:multi[_\s-]*(?:language|lang)|cold[_\s-]*war|modern|vietnam|gulfwar|ww2|wwii(?!_Normandy_Foothold_))(?=$|[_\s-])",
    re.IGNORECASE,
)


def download_filename(filename: str) -> str:
    """Normalize like the Manager's regular .miz export, within the plugin's filename rules."""
    name = filename.strip()
    if name.lower().endswith(".miz.orig"):
        name = name[:-9] + ".miz"
    elif not name.lower().endswith(".miz"):
        name += ".miz"
    if not _safe_mission_name(name) or re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]) *\.", name, re.IGNORECASE):
        raise ValueError("Invalid mission filename.")
    return name


def _download_name(name: str, era: str) -> str:
    if not era:
        return name
    stem = _ERA_AND_LANGUAGE.sub("", name[:-4]).strip("_- ") or "Mission"
    tag = re.sub(r'[<>:"/\\|?*\s\x00-\x1f]', "", era)
    if tag == "WW2" and stem.casefold().startswith("wwii_normandy_foothold_"):
        tag = ""
    result = f"{stem}_{tag}.miz" if tag else f"{stem}.miz"
    if not _safe_mission_name(result):
        raise ValueError("The Config era does not produce a valid mission filename.")
    return result


def _mission_era(entry, current, defaults):
    if _saves_filename(entry, "") == CONFIG_WW2:
        era = "WW2"
    else:
        try:
            doc = configimport.read_config(current.text if current.present else defaults)
        except ValueError:
            # Allow the operator to install the mission with the Config update unchecked.
            return ""
        era = doc.setting("Era").value.strip() if "Era" in doc and doc.setting("Era").value_type == "string" else ""
    return era


async def review_download(server, asset: releases.ReleaseAsset, release: str) -> MissionDownload:
    """Inspect the verified archive and this instance's Saves file without writing either."""
    # Keep one verified release mission for confirmation. Never cache the destination state.
    key = ("release-download",)
    hit, cached = _cache_get(key)
    if hit and cached[:2] == (release, asset):
        _, _, name, data, entry, defaults, options = cached
    else:
        raw = await releases.download(asset, max_bytes=filesupdate.MAX_MISSION_BYTES)
        name, data = await asyncio.to_thread(mission_from_release_zip, raw, release,
                                            max_bytes=filesupdate.MAX_MISSION_BYTES)
        entry, defaults = _extract_embedded(data, None)
        try:
            options = await asyncio.to_thread(missionoptions.inspect, data)
        except (ValueError, KeyError, zipfile.BadZipFile):
            options = None  # An unfamiliar mission layout can still be installed unchanged.
        _cache_put(key, (release, asset, name, data, entry, defaults, options))

    current = await read_saves(server, {"config_entry": entry})
    era = _mission_era(entry, current, defaults)
    name = _download_name(name, era)
    directory = await server.get_missions_dir()
    exists = await _saves_exists(server.node, directory, name)
    identity = (server.node.name, server.name, directory, release, asset.name, asset.digest,
                name, current.path, current.revision or "")
    revision = sha256("\0".join(identity).encode("utf-8")).hexdigest()
    return MissionDownload(name, data, directory, entry, defaults, current, era, exists, revision, options)


def _inspect_upload(data: bytes):
    """Recognize the same missions as the picker, without extracting or executing scripts."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = filesupdate._members(archive)
            configs = [_posix(name).casefold() for name in members if _posix(name).casefold() in _CONFIG_ENTRIES]
            if not configs or len(set(configs)) != len(configs):
                raise ValueError("Choose a Foothold mission with an unambiguous embedded Config.")
            if any(members[name].file_size > 512 * 1024 for name in members
                   if _posix(name).casefold() in _CONFIG_ENTRIES):
                raise ValueError("The embedded Config exceeds 512 KB.")
            with archive.open("mission") as mission:
                if not re.match(rb"\s*mission\s*=\s*\{", mission.read(1024).removeprefix(b"\xef\xbb\xbf")):
                    raise ValueError("The file does not contain a DCS mission.")
            if archive.testzip() is not None:
                raise ValueError("The mission archive is damaged.")
    except (zipfile.BadZipFile, KeyError, RuntimeError, EOFError, OSError, zlib.error) as error:
        raise ValueError("Choose a valid, unencrypted DCS .miz file.") from error
    parsed = _parse_mission_bytes(data)
    if parsed is None:
        raise ValueError("Could not identify a Foothold Config in this mission.")
    defaults = _extract_embedded(data, parsed.config_entry)[1]
    if "\x00" in defaults or defaults.startswith("\x1b"):
        raise ValueError("The embedded Config must be Lua source text.")
    return parsed, defaults


async def review_upload(server, name: str, data: bytes) -> tuple[MissionDownload, MissionInfo]:
    """Inspect one local .miz. Keep its actual name until the operator chooses another."""
    name = posixpath.basename(_posix(name))
    if not name.lower().endswith(".miz"):
        raise ValueError("Choose a .miz file.")
    parsed, defaults = await asyncio.to_thread(_inspect_upload, data)
    entry = parsed.config_entry
    current = await read_saves(server, {"config_entry": entry})
    directory = await server.get_missions_dir()
    exists = _safe_mission_name(name) and await _saves_exists(server.node, directory, name)
    era = _mission_era(entry, current, defaults)
    plan = MissionDownload(name, data, directory, entry, defaults, current, era, exists, secrets.token_urlsafe(24))
    info = MissionInfo(name, "", "", entry, parsed.release, parsed.mission_version, parsed.map, False, current.present)
    return plan, info


def record_upload(server, path: str, info: MissionInfo) -> None:
    """Refresh the picker after a successful, byte-for-byte upload."""
    # A remote node caches the two directory listings for 60 seconds.
    clear_listing = getattr(server.node.list_directory, "cache_clear", None)
    if clear_listing:
        clear_listing()
    # The next picker request need not transfer the entire mission back from that node.
    _cache_put(_cache_key(server, path), _ParsedMission(info.config_entry, info.release, info.mission_version, info.map))


async def install_mission(server, name: str, data: bytes) -> WriteResult:
    if not _safe_mission_name(name):
        raise ValueError("Invalid Foothold mission filename.")
    directory = await server.get_missions_dir()
    await server.node.create_directory(directory)
    path = _join(directory, name)
    status = await _write_bytes(server.node, path, data, overwrite=False, suffix=".miz")
    if _status_label(status) == "FILE_EXISTS":
        return WriteResult(ok=False, path=path, status="already_present")
    if not _upload_ok(status):
        return WriteResult(ok=False, path=path, status="write_failed",
                           error=f"Node refused the write: {_status_label(status)}")
    return WriteResult(ok=True, path=path, status="ok")


def proposed_config(plan: MissionDownload) -> str:
    """Build the same checked Saves text for preview and installation."""
    previous = configimport.read_config(plan.current.text) if plan.current.present else None
    return merged_config(plan.entry, configimport.read_config(plan.defaults), previous, plan.era)


def merged_config(entry: str, defaults: configdoc.ConfigDocument, previous: configdoc.ConfigDocument | None,
                  era: str, *, clean: configdoc.ConfigDocument | None = None) -> str:
    """Keep compatible instance settings and validate the resulting Config before installation."""
    ww2 = config_variant(entry) == "WW2"
    if not defaults.sections or ("Era" in defaults) == ww2 or ("AllowedWW2Planes" in defaults) != ww2:
        raise ValueError("Invalid mission Config.")
    text = defaults.text
    if previous is not None:
        if ("Era" in previous) == ww2 or ("AllowedWW2Planes" in previous) != ww2:
            raise ValueError("Check the existing Config before updating this mission.")
        old, new = previous.stamps.get("release"), defaults.stamps.get("release")
        if old and new and filesupdate._version(old.value) > filesupdate._version(new.value):
            raise ValueError("The existing Config is newer than this release.")
        if not ww2:
            saved = previous.setting("Era")
            if saved.value_type != "string" or not saved.value.strip():
                raise ValueError("Check the existing Config before updating this mission.")
            era = era or saved.value
        text = configimport.merge(defaults, previous, clean=clean)
        if not ww2:
            merged = configdoc.parse(text)
            if "Era" not in merged or merged.setting("Era").value != era:
                raise ValueError("This Config update would change the current era.")
    syntax = validate_text(text)
    if not syntax.ok:
        raise ValueError(syntax.error or "Invalid mission Config.")
    return text


def pending_items(raw: bytes, revision: str) -> dict:
    """Only show identifiers for the exact Config that introduced them."""
    try:
        records = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    items = records.get(revision) if isinstance(records, dict) else None
    if not isinstance(items, dict) or not all(
            isinstance(rows, list) and all(isinstance(row, str) for row in rows) for rows in items.values()):
        return {}
    return items


def pending_update(current: TargetText, text: str, added: dict, pending: dict) -> str:
    """Keep unreviewed additions through consecutive releases. Never store Config values."""
    items = dict(added)
    if pending:
        saved = configdoc.parse(text)
        for key, rows in pending.items():
            field = saved.settings_by_key.get(key)
            if field is None:
                continue
            if not rows:
                items[key] = []
                continue
            if field.string_list:
                available = {r.value for r in field.string_list.active + field.string_list.commented}
            else:
                available = {str(r.key) for r in field.rows}
            remaining = [r for r in rows if r in available]
            if remaining:
                items[key] = remaining + items.get(key, [])
    if not items:
        return ""
    # Stage before replacing the Config. If the write fails the previous revision still works.
    records = {current.revision: pending} if pending else {}
    records[sha256(text.encode("utf-8")).hexdigest()] = items
    return json.dumps(records, ensure_ascii=False)


async def config_additions(server, target: TargetText) -> dict:
    key = (server.node.name, _posix(target.path).casefold())
    revision, items = _CONFIG_ADDITIONS.get(key, (None, {}))
    if revision == target.revision:
        return items
    try:
        raw = await server.node.read_file(target.path + ".new.json")
    except FileNotFoundError:
        return {}
    return pending_items(raw, target.revision) if isinstance(raw, bytes) else {}


@asynccontextmanager
async def config_write_lock(node, path: str):
    """Serialize Manager saves, marker changes and auto-updates of the same Saves file.

    On a non-master node the advisory lock over the cluster pool waits at most the pool's
    ``database.lock_timeout``; a contended lock then raises
    ``psycopg.errors.LockNotAvailable``.
    """
    key = (node.name, _posix(path).casefold())
    lock = _CONFIG_WRITE_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        if getattr(node, "master", True):
            yield
            return
        # A proxy and its agent run in different processes. Both use the cluster pool.
        resource = f"foothold-config:{key[0]}:{key[1]}"
        async with node.cpool.connection() as conn:
            async with conn.transaction():
                try:
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                                       (resource,))
                except psycopg.errors.LockNotAvailable:
                    log.warning("Foothold: could not write-lock %s within database.lock_timeout",
                                path)
                    raise
                yield


async def start_badge_session(servers) -> None:
    """Forget previous NEW markers on plugin initialization, including a reload."""
    global _badge_session_start
    _badge_session_start = time.time()
    _CONFIG_ADDITIONS.clear()
    _badge_instances.clear()
    for server in servers:
        await _reset_badges(server)


async def _reset_badges(server, *, late=False) -> None:
    node, directory = server.node, _instance_saves_dir(server)
    instance = (node.name, _posix(directory).casefold())
    if instance in _badge_instances:
        return
    for name in CONFIG_FILES.values():
        path = _join(directory, name)
        try:
            async with config_write_lock(node, path):
                if late:
                    # Preserve additions written by an agent since this bot started.
                    files = await node.list_files(directory, pattern=name + ".new.json")
                    if not files or files[0][2] >= _badge_session_start:
                        continue
                await node.remove_file(glob.escape(path + ".new.json"))
        except FileNotFoundError:
            pass
        except Exception as error:
            node.log.warning("Foothold: could not clear NEW markers for %s: %s", path, error)
    _badge_instances.add(instance)


async def mark_reviewed(server, target: TargetText, *, fields: set[str] | None = None) -> bool:
    key = (server.node.name, _posix(target.path).casefold())
    async with config_write_lock(server.node, target.path):
        current = await _read_text_file(server.node, target.path)
        if current.revision != target.revision:
            return False
        items = await config_additions(server, current)
        remaining = {name: rows for name, rows in items.items() if name not in fields} if fields is not None else {}
        if len(remaining) == len(items):
            return True
        if _CONFIG_ADDITIONS.get(key, (None,))[0] == current.revision:
            _CONFIG_ADDITIONS[key] = (current.revision, remaining)
        elif remaining:
            data = json.dumps({current.revision: remaining}, ensure_ascii=False).encode("utf-8")
            return _upload_ok(await _write_bytes(server.node, target.path + ".new.json", data,
                                                 overwrite=True, suffix=".json"))
        else:
            await server.node.remove_file(glob.escape(target.path + ".new.json"))
            _CONFIG_ADDITIONS.pop(key, None)
        return True


async def write_updated_config(server, target, current: TargetText, text: str, *, previous=None,
                               values_only=False, make_backup=False, remember=False) -> WriteResult:
    """Only a successful replacement can introduce new settings or list entries."""
    added = {}
    if current.present and not values_only:
        added = configimport.additions(previous or configimport.read_config(current.text), configdoc.parse(text))
    pending = ""
    if remember and current.present:
        pending = pending_update(current, text, added, await config_additions(server, current))
    result = await write_target(server, target, text, create_only=not current.present,
                                expected_revision=current.revision, pending=pending)
    if result.ok and added and not remember:
        if len(_CONFIG_ADDITIONS) >= CACHE_MAX:
            _CONFIG_ADDITIONS.pop(next(iter(_CONFIG_ADDITIONS)))
        key = (server.node.name, _posix(result.path).casefold())
        _CONFIG_ADDITIONS[key] = (sha256(text.encode("utf-8")).hexdigest(), added)
    return result


async def _install_variants(server, plan, data, variants):
    for name in variants:
        download_filename(name)
        if await _saves_exists(server.node, plan.directory, name):
            return WriteResult(ok=False, path=name, status="already_present")
    written = []
    try:
        raw, edits = await asyncio.to_thread(missionweather.prepare, data, variants.values())
        for name, changes in zip(variants, edits):
            copy = await asyncio.to_thread(missionweather.render, data, raw, changes)
            result = await install_mission(server, name, copy)
            if not result.ok:
                if not written:
                    return result
                raise ValueError(f"{name}: {result.error or result.status}")
            written.append(name)
            del copy
    except (OSError, RuntimeError, ValueError, KeyError, zipfile.BadZipFile, NotImplementedError) as error:
        if written:
            raise ValueError(f"Installed only {', '.join(written)}. Config and rotation skipped. {error}") from error
        raise ValueError(f"Could not prepare mission copies. {error}") from error
    return result


async def install_download(server, plan: MissionDownload, *, update_config: bool,
                           filename: str | None = None, options=None, variants=None) -> tuple[WriteResult, WriteResult | None]:
    """Preflight the optional merge, then write it only after a new mission was installed."""
    try:
        name = download_filename(plan.name if filename is None else filename)
    except ValueError:
        return WriteResult(ok=False, path="", status="invalid_name"), None
    if not variants and plan.exists and name.casefold() == plan.name.casefold():
        return WriteResult(ok=False, path=_join(plan.directory, plan.name), status="already_present"), None
    current = plan.current
    target = {"config_entry": plan.entry}
    text = proposed_config(plan) if update_config else plan.defaults

    data = plan.data
    if options:
        try:
            data = await asyncio.to_thread(missionoptions.apply, data, plan.options, options)
        except (KeyError, zipfile.BadZipFile, NotImplementedError) as error:
            raise ValueError("Could not verify the mission options copy.") from error
    if variants:
        result = await _install_variants(server, plan, data, variants)
    else:
        result = await install_mission(server, name, data)
    if not result.ok or not update_config or (current.present and current.text == text):
        return result, None
    try:
        config = await write_updated_config(server, target, current, text, remember=True)
    except (OSError, RuntimeError, ValueError) as error:
        config = WriteResult(ok=False, path=current.path, status="write_failed", error=str(error))
    return result, config


async def install_files_copy(server, mission: MissionInfo, tag: str, data: bytes) -> WriteResult:
    """Install a new release-labelled copy without replacing the selected mission."""
    return await install_mission(server, f"{mission.name[:-4]} - {tag} (files).miz", data)


async def write_target(server, mission, text: str, *, create_only: bool = False,
                       expected_revision: str | None = None, make_backup: bool = False, pending: str = "") -> WriteResult:
    """Validate and write the Saves Config. Legacy make_backup arguments no longer create sidecars."""
    node = server.node
    if not isinstance(text, str):
        return WriteResult(ok=False, path="", status="invalid", error="text must be a string")
    path = await saves_path(server, mission)
    syntax = await asyncio.to_thread(validate_text, text)
    if not syntax.ok:
        return WriteResult(ok=False, path=path, status="invalid",
                           error=syntax.error or "Lua syntax error")
    data = text.encode("utf-8")
    # Missions sharing a Saves Config also share its revision check.
    key = (node.name, _posix(path).casefold())
    async with config_write_lock(node, path):
        if create_only:
            await node.create_directory(_instance_saves_dir(server))
            status = await _write_bytes(node, path, data, overwrite=False)
            if _status_label(status) == "FILE_EXISTS":
                return WriteResult(ok=False, path=path, status="already_present")
            if not _upload_ok(status):
                return WriteResult(ok=False, path=path, status="write_failed",
                                   error=f"Node refused the write: {_status_label(status)}")
            _CONFIG_ADDITIONS.pop(key, None)
            clear_listing = getattr(node.list_directory, "cache_clear", None)
            if clear_listing:
                clear_listing()
            return WriteResult(ok=True, path=path, status="ok", created=True)

        if expected_revision is not None:
            try:
                raw = await node.read_file(path)
            except FileNotFoundError:
                raw = None
            revision = sha256(raw).hexdigest() if isinstance(raw, (bytes, bytearray)) else None
            if revision != expected_revision:
                return WriteResult(ok=False, path=path, status="stale")
        if pending:
            status = await _write_bytes(node, path + ".new.json", pending.encode("utf-8"), overwrite=True, suffix=".json")
            if not _upload_ok(status):
                return WriteResult(False, path, "write_failed", error="Could not save new Config items.")
        status = await _write_bytes(node, path, data, overwrite=True)
        if not _upload_ok(status):
            return WriteResult(ok=False, path=path, status="write_failed",
                               error=f"Node refused the write: {_status_label(status)}")
        _CONFIG_ADDITIONS.pop(key, None)
        return WriteResult(ok=True, path=path, status="ok")
