"""Allowed-weapons matrix: DCS Lua generation, source fingerprints and the two caches.

The generator executes the DCS Lua module files in an embedded Lua 5.1 runtime and captures
what they declare instead of parsing them by hand:

* Every aircraft root's weapon files calling ``declare_weapon`` / ``declare_loadout`` build a
  CLSID -> weapon typeName table. ``declare_weapon`` records the weapon's own
  ``wsTypeOfWeapon`` table identity and its ``name`` field; ``declare_loadout`` resolves its
  ``attribute`` / ``wsTypeOfWeapon`` against that table, or against the wsType numeric code
  through the ``Scripts/Database/wsTypes.lua`` identifier sections.
* Every ``<root>/**/<Type>.lua`` file calling ``add_aircraft`` and using ``pylon``/``Pylons``
  yields the aircraft type name and every station CLSID. The ``pylon`` stub returns a station
  table with a ``Launchers`` list, so modules that assemble their station tables in code
  (helpers appending ``pylon_loadout`` entries) are captured too.
* Each aircraft type also takes the CLSIDs of its module's ``UnitPayloads/<Type>.lua`` preset
  file (rearm-menu presets). Those files are executed in the Lua sandbox with the permissive
  global fallback for task globals and every ``payloads[].pylons[].CLSID`` is collected.
* The allowed set of an aircraft is the union of its station CLSIDs and its preset CLSIDs.
* A ``make_flyable('<Type>', ...)`` call during module execution records a flyable type name;
  only aircraft whose type name is in that set are written. When no ``make_flyable`` call is
  found the filter is skipped and every aircraft is kept.
* A CLSID is kept only when it resolves to a weapon typeName; everything else is reported as
  unresolved and never written. An aircraft whose resolved set is empty is dropped from the
  written matrix entirely, so it stays unknown to the detector instead of flagging everything.

Two maps are built and cached separately under the bot root's ``.cache/anticheat``:

* The general map comes from one DCS installation's ``CoreMods/aircraft`` and
  ``Mods/aircraft``. It is cached at
  ``<bot root>/.cache/anticheat/general/<install hash>/allowed_weapons.json`` so every
  instance on the node shares it; the install hash keeps two installations apart.
* The mod map comes from one instance's ``<instance home>/Mods/aircraft`` only. It is cached
  at ``<bot root>/.cache/anticheat/mods/<instance>/allowed_weapons.json``. An instance
  without mod aircraft caches an empty map.

The effective matrix for a server is the general map updated with the mod map: a mod typeName
wins for its own aircraft type. Shipped entries missing from the general map fill the gaps.
Each cache stores ``{"fingerprint": ..., "aircraft": {...}}``; a fingerprint covers every
generation input file (path, size and mtime), the roots themselves and, for the general map,
``Scripts/Database/wsTypes.lua``. The fingerprint is stat-only: it never reads file content.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path

from .detectors import DEFAULT_ALLOWLIST_FILE, MAX_ALLOWLIST_BYTES, load_weapon_allowlist

# wsType second-level code -> typeName middle segment.
PREFIX_BY_WS_TYPE = {
    4: "missiles",
    5: "bombs",
    6: "shells",
    7: "nurs",
    8: "torpedos",
    15: "containers",
}

CACHE_FILENAME = "allowed_weapons.json"
GENERAL_CACHE_SUBDIR = ("general",)
MODS_CACHE_SUBDIR = ("mods",)
BOT_ROOT = Path(__file__).resolve().parents[2]


def default_cache_root() -> Path:
    """The bot-root cache directory for anticheat allowlist maps."""
    return BOT_ROOT / ".cache" / "anticheat"


CACHE_ROOT = default_cache_root()

# Lua prelude shared by every sandbox: a permissive unknown-global fallback (arity
# agnostic, callable, arithmetic-safe) and stdout silence for module print() calls.
LUA_PRELUDE = r"""
__permissive = {}
setmetatable(__permissive, {
  __index = function() return __permissive end,
  __call = function() return __permissive end,
  __concat = function() return '' end,
  __add = function() return 0 end, __sub = function() return 0 end,
  __mul = function() return 0 end, __div = function() return 0 end,
  __pow = function() return 0 end, __unm = function() return 0 end,
  __mod = function() return 0 end, __len = function() return 0 end,
  __tostring = function() return '' end,
  __eq = function() return false end, __lt = function() return false end,
  __le = function() return false end,
})
setmetatable(_G, {__index = function(t, k)
  if type(k) == 'string' then return __permissive end
end})
print = function() end
"""

LUA_WEAPON_CAPTURE = r"""
__weapon_map = {}
__type_by_id = {}
__loadouts = {}
__WS_PREFIX = {[4]='missiles',[5]='bombs',[6]='shells',[7]='nurs',[8]='torpedos',[15]='containers'}
local function mktype(t)
  local w = t.wsTypeOfWeapon
  if type(w) == 'string' then return w end
  if type(w) == 'table' then
    local p = __WS_PREFIX[w[2]]
    if p and type(t.name) == 'string' and t.name ~= '' then
      return 'weapons.' .. p .. '.' .. t.name
    end
  end
end
__on_weapon = function(t)
  if type(t) ~= 'table' or type(t.name) ~= 'string' or t.name == '' then return end
  local w = t.wsTypeOfWeapon
  if type(w) ~= 'table' then return end
  local tn = mktype(t)
  if not tn then return end
  __weapon_map[w] = tn
  local code = (type(w[4]) == 'number') and w[4] or rawget(_G, t.name)
  if type(w[2]) == 'number' and type(w[3]) == 'number' and type(code) == 'number' then
    local k = w[2] .. ':' .. w[3] .. ':' .. code
    local byid = __type_by_id[k]
    if not byid then byid = {}; __type_by_id[k] = byid end
    if #byid == 0 then byid[1] = tn
    elseif byid[#byid] ~= tn then byid[#byid + 1] = tn end
  end
end
__on_loadout = function(t)
  if type(t) ~= 'table' then return end
  local clsid = t.CLSID
  if type(clsid) ~= 'string' or clsid == '' then return end
  local attr = t.wsTypeOfWeapon or t.attribute
  if type(attr) == 'string' then __loadouts[clsid] = attr; return end
  if type(attr) ~= 'table' then return end
  local tn = __weapon_map[attr]
  if tn then __loadouts[clsid] = tn; return end
  if type(attr[2]) == 'number' and type(attr[3]) == 'number' and type(attr[4]) == 'number' then
    local byid = __type_by_id[attr[2] .. ':' .. attr[3] .. ':' .. attr[4]]
    if byid and #byid == 1 then __loadouts[clsid] = byid[1]; return end
  end
  if type(attr[2]) == 'number' and type(attr[4]) == 'number' then
    local ws = __type_by_id['ws:' .. attr[2] .. ':' .. attr[4]]
    if type(ws) == 'string' then __loadouts[clsid] = ws; return end
  end
end
local function tok_key(s)
  return (s:lower():gsub('_', ''):gsub('-', ''))
end
__resolve_token = function(clsid)
  local tok = clsid:match('^{(.*)}$') or clsid
  local tn = __type_by_id['nm:' .. tok_key(tok)]
  if type(tn) == 'string' then return tn end
  return nil
end
declare_weapon = __on_weapon
declare_loadout = __on_loadout
"""

LUA_WEAPON_STUBS = r"""
declare_plugin = function() end
plugin_done = function() end
mount_vfs_model_path = function() end
mount_vfs_texture_path = function() end
update_plugin = function() end
_ = function(s) return s end
predefined_warhead = function(n) return {name = n} end
gun_mount = function() return {} end
get_predefined_aircraft_gunpod = function() return {} end
predefined_fm = function() return __permissive end
predefined_engine = function() return __permissive end
Get_Combined_GUISettings_Preset = function() return {} end
Get_Visuals_GUISettings_Preset = function() return {} end
Get_Fuze_GUISettings_Preset = function() return {} end
Get_LGU_GUISettings_Preset = function() return {} end
Get_Attack_GUISettings_Preset = function() return {} end
Get_Bomb_GUISettings_Preset = function() return {} end
declare_sensor = function() end
function copy_recursive(a, b, seen)
  seen = seen or {}
  for k, v in pairs(b) do
    if type(v) == 'table' then
      if not seen[v] then
        seen[v] = {}
        local t = (type(a[k]) == 'table') and a[k] or {}
        a[k] = t
        copy_recursive(t, v, seen)
      end
    else
      a[k] = v
    end
  end
  return a
end
function __safe_dofile(path)
  local f = io.open(path, 'r')
  if not f then return end
  local src = f:read('*a'); f:close()
  local fn = loadstring(src, path)
  if not fn then return end
  pcall(fn)
end
dofile = __safe_dofile
"""

LUA_AIRCRAFT_CAPTURE = r"""
__aircraft = {}
__flyable = {}
function make_flyable(t, ...)
  if type(t) == 'string' and t ~= '' then __flyable[t] = true end
  return {}
end
local function collect(v, depth, found)
  if type(v) ~= 'table' or depth > 12 then return end
  local c = v.CLSID
  if type(c) == 'string' then found[c] = true end
  for k, x in pairs(v) do
    if type(x) == 'table' then collect(x, depth + 1, found)
    elseif type(x) == 'string' and type(k) == 'string' and k:lower() == 'clsid' then
      found[x] = true
    end
  end
end
function pylon(...)
  local result = { Launchers = {} }
  local found = {}
  for _, a in ipairs({...}) do
    if type(a) == 'table' then collect(a, 0, found) end
  end
  for clsid, _ in pairs(found) do
    result.Launchers[#result.Launchers + 1] = {CLSID = clsid}
  end
  return result
end
function add_aircraft(t)
  if type(t) ~= 'table' then return {} end
  local name = t.Name
  if type(name) ~= 'string' or name == '' then return {} end
  if __aircraft[name] == nil then __aircraft[name] = {} end
  if t.Pylons then collect(t.Pylons, 0, __aircraft[name]) end
  return {}
end
function _ (s) return s end
function joinTbl(orig, to, from)
  for _, v in ipairs(orig or {}) do to[#to + 1] = v end
  for _, v in ipairs(from or {}) do to[#to + 1] = v end
  return to
end
function copy_recursive(a, b, seen)
  seen = seen or {}
  for k, v in pairs(b) do
    if type(v) == 'table' then
      if not seen[v] then
        seen[v] = {}
        local t = (type(a[k]) == 'table') and a[k] or {}
        a[k] = t
        copy_recursive(t, v, seen)
      end
    else
      a[k] = v
    end
  end
  return a
end
function applyRewriteSettings(src, dst)
  if type(src) == 'table' and type(dst) == 'table' then
    for k, v in pairs(src) do if dst[k] == nil then dst[k] = v end end
  end
  return dst
end
function __safe_dofile(path)
  local f = io.open(path, 'r')
  if not f then return end
  local src = f:read('*a'); f:close()
  local fn = loadstring(src, path)
  if not fn then return end
  pcall(fn)
end
dofile = __safe_dofile
"""

LUA_PRESET_CAPTURE = r"""
function __preset_clsids(source, name)
  local fn = loadstring(source, name)
  if not fn then return {} end
  local ok, result = pcall(fn)
  if not ok or type(result) ~= 'table' then return {} end
  local found = {}
  local payloads = result.payloads
  if type(payloads) ~= 'table' then return found end
  for _, payload in pairs(payloads) do
    if type(payload) == 'table' and type(payload.pylons) == 'table' then
      for _, station in pairs(payload.pylons) do
        if type(station) == 'table' then
          local clsid = station.CLSID
          if type(clsid) == 'string' and clsid ~= '' then
            found[#found + 1] = clsid
          end
        end
      end
    end
  end
  return found
end
"""


def _lua51():
    """The lupa Lua 5.1 binding, imported on demand so a missing lupa never blocks a plugin."""
    try:
        import lupa.lua51 as lua51
    except ImportError as exc:  # pragma: no cover - lupa is a bot dependency
        raise RuntimeError("allowed-weapons generation needs lupa (lua51): %s" % exc) from exc
    return lua51


def aircraft_roots(dcs_path: str, extra_roots: list[str | Path] | None = None) -> list[Path]:
    """Aircraft module roots in override order: the DCS install roots, then each extra root."""
    roots = [
        Path(dcs_path) / "CoreMods" / "aircraft",
        Path(dcs_path) / "Mods" / "aircraft",
    ]
    for extra in extra_roots or []:
        if not extra:
            continue
        path = Path(extra)
        if path not in roots:
            roots.append(path)
    return roots


def _iter_lua(roots: list[Path]) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                if name.endswith(".lua"):
                    files.append(Path(dirpath) / name)
    return sorted(files)


def _rel(path: Path, dcs_path: str) -> str:
    try:
        return path.relative_to(dcs_path).as_posix()
    except ValueError:
        return path.as_posix()


def _lua_open(dcs_path: str, prelude: str = LUA_PRELUDE):
    """Fresh Lua runtime with the wsTypes constants and the shared prelude loaded."""
    runtime = _lua51().LuaRuntime(unpack_returned_tuples=True)
    ws_types = Path(dcs_path) / "Scripts" / "Database" / "wsTypes.lua"
    if ws_types.is_file():
        source = ws_types.read_text(encoding="utf-8", errors="replace")
        chunk = runtime.eval("function(s, p) return loadstring(s, p) end")(source, "wsTypes.lua")
        if chunk is not None:
            try:
                chunk()
            except Exception:  # noqa: BLE001 - constants file is best effort
                pass
    runtime.execute(prelude)
    return runtime, runtime.globals()


def _load_chunk(runtime, source: str, name: str):
    chunk = runtime.eval("function(s, p) return loadstring(s, p) end")(source, name)
    if chunk is None:
        raise RuntimeError("syntax error")
    chunk()


def _ws_section_map(dcs_path: str) -> dict[tuple[int, int], str]:
    """(category prefix, numeric wsType code) -> wsTypes.lua identifier, unique keys only."""
    ws_types = Path(dcs_path) / "Scripts" / "Database" / "wsTypes.lua"
    if not ws_types.is_file():
        return {}
    lines = ws_types.read_text(encoding="utf-8", errors="replace").splitlines()

    def section_prefix(header: str) -> int | None:
        low = header.lower()
        if "wstype" in low or set(low) <= set("- "):
            return None
        if any(k in low for k in ("air-to-air", "air-to-surface", "surface-to-air",
                                  "surface-to-surface", "added missiles", "ракеты")):
            return 4
        if "bomb" in low or "бомб" in low:
            return 5
        if "контейнер" in low or "балочн" in low or "баки" in low:
            return 15
        if any(k in low for k in ("гидр", "rocket", "снаряд", "lau_68", "lau_131")):
            return 7
        if "пушки" in low:
            return 6
        return None

    non_weapon = ("корабл", "наземн", "объект", "техник", "пво", "самолет", "самолёт",
                  "вертолет", "аэродром", "snars", "parts", "airplane", "дозвук",
                  "констант", "last")
    current: int | None = None
    seen: dict[tuple[int, int], set[str]] = {}
    for line in lines:
        stripped = line.strip()
        if (stripped.startswith("--") and "=" not in stripped
                and re.search(r"[A-Za-zА-Яа-я]", stripped)):
            prefix = section_prefix(stripped)
            if prefix is not None:
                current = prefix
            elif any(k in stripped.lower() for k in non_weapon):
                current = None
            continue
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\d+)\s*;", line)
        if match and current is not None:
            seen.setdefault((current, int(match.group(2))), set()).add(match.group(1))
    return {key: next(iter(names)) for key, names in seen.items() if len(names) == 1}


def _build_loadouts(dcs_path: str, roots: list[Path], runtime, g,
                    skipped: list[dict]) -> dict[str, str]:
    core = Path(dcs_path) / "CoreMods" / "aircraft"
    primary = core if core in roots or not roots else roots[0]
    weapon_pack = primary / "AircraftWeaponPack"

    def run(path: Path, module_root: Path) -> None:
        rel = _rel(path, dcs_path)
        source = path.read_text(encoding="utf-8", errors="replace")
        g["current_mod_path"] = str(module_root)
        g["__DCS_VERSION__"] = "0"
        try:
            _load_chunk(runtime, source, path.name)
        except Exception as exc:  # noqa: BLE001 - a module that does not evaluate is skipped
            skipped.append({"file": rel, "reason": str(exc).splitlines()[0][:200]})

    if weapon_pack.is_dir():
        entry = weapon_pack / "entry.lua"
        if entry.is_file():
            run(entry, weapon_pack)
        else:
            for path in _iter_lua([weapon_pack]):
                run(path, weapon_pack)

    for root in roots:
        if not root.is_dir():
            continue
        is_primary = root == primary
        for path in _iter_lua([root]):
            if weapon_pack in path.parents or "UnitPayloads" in path.parts:
                continue
            if is_primary and path.name == "entry.lua":
                continue
            try:
                source = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "declare_loadout" not in source and "declare_weapon" not in source:
                continue
            rel_parts = path.relative_to(root).parts
            module_root = root / rel_parts[0]
            run(path, module_root)
    return {key: value for key, value in g["__loadouts"].items()}


def _scan_aircraft_file(path: Path, module_root: Path
                        ) -> tuple[dict[str, set[str]], set[str]]:
    """Execute one Lua file; return its aircraft stations and flyable type names."""
    runtime, g = _lua_open_for_aircraft()
    runtime.execute(LUA_AIRCRAFT_CAPTURE)
    g["current_mod_path"] = str(module_root)
    source = path.read_text(encoding="utf-8", errors="replace")
    _load_chunk(runtime, source, path.name)
    result: dict[str, set[str]] = {}
    for name, clsids in g["__aircraft"].items():
        result[str(name)] = {str(clsid) for clsid in clsids}
    flyable = {str(name) for name in g["__flyable"]}
    return result, flyable


def _lua_open_for_aircraft():
    """Lua runtime with no wsTypes constants: only the prelude is needed for stations."""
    runtime = _lua51().LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(LUA_PRELUDE)
    return runtime, runtime.globals()


def _scan_preset_file(path: Path) -> set[str]:
    """Execute one ``UnitPayloads/<Type>.lua`` preset file and return its station CLSIDs."""
    runtime, g = _lua_open_for_aircraft()
    runtime.execute(LUA_PRESET_CAPTURE)
    source = path.read_text(encoding="utf-8", errors="replace")
    found = g["__preset_clsids"](source, path.name)
    return {str(clsid) for clsid in found.values()}


def _scan_root(root: Path, dcs_path: str, resolve, skipped: list[dict]
               ) -> tuple[dict[str, set[str]], int, set[str]]:
    found_aircraft: dict[str, set[str]] = {}
    flyable: set[str] = set()
    unresolved = 0
    station_modules = [
        child for child in sorted(root.iterdir())
        if child.is_dir() and child.name != "AircraftWeaponPack"
    ] if root.is_dir() else []

    def collect_aircraft(found: dict[str, set[str]], module_root: Path) -> None:
        nonlocal unresolved
        for name, clsids in found.items():
            allowed = found_aircraft.setdefault(name, set())
            for clsid in clsids:
                type_name = resolve(clsid)
                if type_name:
                    allowed.add(type_name)
                else:
                    unresolved += 1
            preset = module_root / "UnitPayloads" / f"{name}.lua"
            if not preset.is_file():
                continue
            try:
                preset_clsids = _scan_preset_file(preset)
            except Exception as exc:  # noqa: BLE001 - a preset that does not evaluate is skipped
                skipped.append({"file": _rel(preset, dcs_path),
                                "reason": str(exc).splitlines()[0][:200]})
                continue
            for clsid in preset_clsids:
                type_name = resolve(clsid)
                if type_name:
                    allowed.add(type_name)
                else:
                    unresolved += 1

    for module_root in station_modules:
        entry = module_root / "entry.lua"
        scanned = False
        if entry.is_file():
            try:
                found, entry_flyable = _scan_aircraft_file(entry, module_root)
            except Exception as exc:  # noqa: BLE001 - a module that does not evaluate is skipped
                skipped.append({"file": _rel(entry, dcs_path),
                                "reason": str(exc).splitlines()[0][:200]})
                found, entry_flyable = {}, set()
            flyable.update(entry_flyable)
            if found:
                collect_aircraft(found, module_root)
                scanned = True
        if scanned:
            continue
        for path in _iter_lua([module_root]):
            if "UnitPayloads" in path.parts or path.name == "entry.lua":
                continue
            try:
                source = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "add_aircraft" not in source or ("pylon" not in source
                                                 and "Pylons" not in source):
                continue
            try:
                found, file_flyable = _scan_aircraft_file(path, module_root)
            except Exception as exc:  # noqa: BLE001 - a module that does not evaluate is skipped
                skipped.append({"file": _rel(path, dcs_path),
                                "reason": str(exc).splitlines()[0][:200]})
                continue
            flyable.update(file_flyable)
            if found:
                collect_aircraft(found, module_root)
            else:
                skipped.append({"file": _rel(path, dcs_path),
                                "reason": "no add_aircraft name"})
    return found_aircraft, unresolved, flyable


def _generate(dcs_path: str, loadout_roots: list[Path], scan_roots: list[Path],
              all_aircraft: bool = False
              ) -> tuple[dict[str, list[str]], dict]:
    """Run the Lua generation over *loadout_roots* and scan aircraft in *scan_roots*.

    An aircraft whose resolved allowed set is empty is dropped from the result. With
    *all_aircraft* true the flyable filter is skipped and every aircraft type is kept.
    """
    dcs_path = str(Path(dcs_path))
    skipped: list[dict] = []
    core_root = Path(dcs_path) / "CoreMods" / "aircraft"

    runtime, g = _lua_open(dcs_path)
    runtime.execute(LUA_WEAPON_CAPTURE)
    runtime.execute(LUA_WEAPON_STUBS)
    section_map = _ws_section_map(dcs_path)
    for (prefix, code), name in section_map.items():
        g["__type_by_id"][f"ws:{prefix}:{code}"] = f"weapons.{PREFIX_BY_WS_TYPE[prefix]}.{name}"
    normalized: dict[str, set[tuple[int, str]]] = {}
    for (prefix, _code), name in section_map.items():
        key = name.lower().replace("_", "").replace("-", "")
        normalized.setdefault(key, set()).add((prefix, name))
    for key, values in normalized.items():
        if len(values) == 1:
            prefix, name = next(iter(values))
            g["__type_by_id"]["nm:" + key] = f"weapons.{PREFIX_BY_WS_TYPE[prefix]}.{name}"

    loadouts = _build_loadouts(dcs_path, loadout_roots, runtime, g, skipped)

    def resolve(clsid: str) -> str | None:
        if clsid in loadouts:
            return loadouts[clsid]
        return g["__resolve_token"](clsid)

    result: dict[str, set[str]] = {}
    unresolved = 0
    mod_aircraft = 0
    flyable: set[str] = set()
    for root in scan_roots:
        root_aircraft, root_unresolved, root_flyable = _scan_root(
            root, dcs_path, resolve, skipped)
        unresolved += root_unresolved
        result.update(root_aircraft)
        flyable.update(root_flyable)
        if root != core_root:
            mod_aircraft += len(root_aircraft)

    empty_dropped = sorted(name for name, weapons in result.items() if not weapons)
    if empty_dropped:
        result = {name: weapons for name, weapons in result.items() if weapons}
    dropped: list[str] = []
    if flyable and not all_aircraft:
        dropped = sorted(name for name in result if name not in flyable)
        result = {name: weapons for name, weapons in result.items() if name in flyable}
    allowlist = {name: sorted(weapons) for name, weapons in sorted(result.items())}
    report = {
        "aircraft": len(allowlist),
        "mod_aircraft": mod_aircraft,
        "weapons_total": sum(len(weapons) for weapons in allowlist.values()),
        "loadouts": len(loadouts),
        "unresolved_clsids": unresolved,
        "flyable_types": len(flyable),
        "dropped": len(dropped),
        "dropped_aircraft": dropped,
        "empty_dropped": len(empty_dropped),
        "empty_dropped_aircraft": empty_dropped,
        "per_aircraft": {name: len(weapons) for name, weapons in allowlist.items()},
        "skipped": sorted(skipped, key=lambda item: item["file"]),
    }
    return allowlist, report


def build_allowlist(dcs_path: str, extra_roots: list[str | Path] | None = None,
                    all_aircraft: bool = False) -> tuple[dict[str, list[str]], dict]:
    """Execute the DCS and extra-root luas and return (allowlist, report).

    Extra roots are scanned after the DCS install root; a later root replaces an earlier
    root's entry for the same aircraft typeName. With *all_aircraft* true the flyable
    filter is skipped (used to build the shipped fallback listing every aircraft type).
    """
    roots = aircraft_roots(dcs_path, extra_roots)
    return _generate(dcs_path, roots, roots, all_aircraft=all_aircraft)


def build_mod_allowlist(dcs_path: str, mods_root: str | Path
                        ) -> tuple[dict[str, list[str]], dict]:
    """Execute one instance's ``Mods/aircraft`` luas and return its mod-only allowlist.

    The DCS installation's weapon pack and wsTypes database still resolve CLSIDs; aircraft
    entries come from *mods_root* only.
    """
    core = Path(dcs_path) / "CoreMods" / "aircraft"
    mods = Path(mods_root)
    loadout_roots = [core, mods] if mods != core else [core]
    return _generate(dcs_path, loadout_roots, [mods])


def _source_stats(root: Path) -> list[tuple[str, int, int]]:
    """Relative path, size and mtime_ns of every Lua file below *root*, deterministically."""
    if not root.is_dir():
        return []
    result: list[tuple[str, int, int]] = []

    def visit(directory: Path, prefix: str) -> None:
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            return
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    visit(Path(entry.path), prefix + entry.name + "/")
                    continue
                if not entry.name.endswith(".lua"):
                    continue
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            result.append((prefix + entry.name, stat.st_size, stat.st_mtime_ns))

    visit(root, "")
    return result


def _digest_root(digest, root: Path) -> None:
    digest.update(b"root\0")
    digest.update(str(root).encode("utf-8"))
    digest.update(b"\0")
    files = _source_stats(root)
    digest.update(b"1\0" if root.is_dir() else b"0\0")
    for rel, size, mtime_ns in files:
        digest.update(b"file\0")
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(size).encode("ascii"))
        digest.update(b"\0")
        digest.update(str(mtime_ns).encode("ascii"))
        digest.update(b"\0")


def compute_fingerprint(dcs_path: str, extra_roots: list[str | Path] | None = None) -> str:
    """SHA-256 over every general input: the DCS aircraft root, each Lua file and wsTypes.lua."""
    digest = hashlib.sha256()
    for root in aircraft_roots(dcs_path, extra_roots):
        _digest_root(digest, root)
    ws_types = Path(dcs_path) / "Scripts" / "Database" / "wsTypes.lua"
    digest.update(b"wsTypes\0")
    try:
        stat = ws_types.stat()
    except OSError:
        digest.update(b"0")
    else:
        digest.update(b"1\0")
        digest.update(str(stat.st_size).encode("ascii"))
        digest.update(b"\0")
        digest.update(str(stat.st_mtime_ns).encode("ascii"))
    return digest.hexdigest()


def compute_mod_fingerprint(mods_root: str | Path) -> str:
    """SHA-256 over one instance's ``Mods/aircraft`` Lua files and the root path."""
    digest = hashlib.sha256()
    _digest_root(digest, Path(mods_root))
    return digest.hexdigest()


_GENERAL_FINGERPRINTS: dict[str, str] = {}
_GENERAL_FINGERPRINTS_LOCK = threading.Lock()


def clear_general_fingerprint_cache() -> None:
    """Forget the process-level general fingerprints so the next resolve re-walks the install."""
    with _GENERAL_FINGERPRINTS_LOCK:
        _GENERAL_FINGERPRINTS.clear()


def general_fingerprint(dcs_path: str, *, recompute: bool = False) -> str:
    """The general fingerprint, memoized per installation path for this process.

    *recompute* true bypasses the memo and refreshes it (used when no general cache file
    exists, so a deleted cache is rebuilt from a fresh walk).
    """
    key = str(Path(dcs_path))
    if not recompute:
        with _GENERAL_FINGERPRINTS_LOCK:
            cached = _GENERAL_FINGERPRINTS.get(key)
        if cached is not None:
            return cached
    value = compute_fingerprint(key)
    with _GENERAL_FINGERPRINTS_LOCK:
        _GENERAL_FINGERPRINTS[key] = value
    return value


def _instance_component(instance: str) -> str:
    """A safe single-directory name for one instance."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(instance).strip())
    if name in ("", ".", ".."):
        name = "instance"
    return name


def cache_path(instance: str) -> Path:
    """The per-instance mod-map cache path under the bot cache root."""
    return CACHE_ROOT.joinpath(*MODS_CACHE_SUBDIR) / _instance_component(instance) \
        / CACHE_FILENAME


def installation_key(dcs_path: str | Path) -> str:
    """Short stable hash of an installation path, used as its cache directory name."""
    return hashlib.sha256(str(Path(dcs_path)).encode("utf-8")).hexdigest()[:16]


def general_cache_path(dcs_path: str | Path) -> Path:
    """The general-map cache file for one DCS installation under the bot cache root."""
    return CACHE_ROOT.joinpath(*GENERAL_CACHE_SUBDIR) / installation_key(dcs_path) \
        / CACHE_FILENAME


def _normalize_aircraft(raw: dict) -> dict[str, frozenset[str]]:
    result: dict[str, frozenset[str]] = {}
    for aircraft, weapons in raw.items():
        if not isinstance(aircraft, str) or not aircraft.strip():
            continue
        if not isinstance(weapons, (list, tuple, set, frozenset)):
            continue
        result[aircraft.strip()] = frozenset(
            weapon for weapon in weapons if isinstance(weapon, str) and weapon)
    return result


def read_cache(path: str | Path) -> dict | None:
    """A validated cache document, or None when missing, unreadable or malformed."""
    target = Path(path)
    try:
        size = target.stat().st_size
        if size > MAX_ALLOWLIST_BYTES:
            return None
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    fingerprint = raw.get("fingerprint")
    aircraft = raw.get("aircraft")
    if not isinstance(fingerprint, str) or not fingerprint or not isinstance(aircraft, dict):
        return None
    return {"fingerprint": fingerprint, "aircraft": _normalize_aircraft(aircraft)}


_WRITE_LOCKS: dict[str, threading.Lock] = {}
_WRITE_LOCKS_GUARD = threading.Lock()


def _cache_write_lock(path: Path) -> threading.Lock:
    """Per-cache-path lock serializing writes across concurrent generation threads."""
    key = str(path)
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(key)
        if lock is None:
            lock = _WRITE_LOCKS[key] = threading.Lock()
        return lock


def write_cache_atomic(path: str | Path, fingerprint: str, aircraft: dict) -> None:
    """Write the cache beside its final name and replace it atomically."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fingerprint": fingerprint,
        "aircraft": {name: sorted(weapons) for name, weapons in sorted(aircraft.items())},
    }
    text = json.dumps(payload, indent=1, sort_keys=True) + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=".allowed_weapons.", suffix=".tmp",
                                     dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _load_fallback(path: str | Path, log: logging.Logger) -> dict[str, frozenset[str]]:
    try:
        return load_weapon_allowlist(str(path))
    except (OSError, ValueError) as exc:
        log.warning("Anticheat: allowed-weapons fallback %s could not be loaded: %s", path, exc)
        return {}


def _log_source(logger: logging.Logger, warned: set[str] | None, key: str,
                level: int, message: str, *args) -> None:
    """Log one matrix-source line; a warning already logged for *key* repeats at INFO."""
    if warned is not None and key in warned:
        logger.info(message, *args)
        return
    if warned is not None:
        warned.add(key)
    logger.log(level, message, *args)


def _write_generation(path: Path, fingerprint: str, entry: dict, cancelled,
                      logger: logging.Logger, label: str, part: str) -> bool:
    """Write *entry* to *path* unless superseded; returns False when the write was skipped."""
    with _cache_write_lock(path):
        if cancelled is not None and cancelled():
            logger.debug("Anticheat: discarding superseded %s allowed-weapons generation "
                         "for %s", part, label)
            return False
        write_cache_atomic(path, fingerprint, entry)
        return True


def _log_flyable_report(logger: logging.Logger, part: str, label: str,
                        report: dict | None) -> None:
    """Log the flyable filter result of one generation when the report carries it."""
    if not isinstance(report, dict) or "flyable_types" not in report:
        return
    if report["flyable_types"]:
        logger.info(
            "Anticheat: allowed-weapons %s for %s: %d flyable types, dropped %d "
            "non-flyable aircraft",
            part, label, report["flyable_types"], report.get("dropped", 0))
    else:
        logger.info(
            "Anticheat: allowed-weapons %s for %s: no make_flyable entries found; "
            "kept all %d aircraft",
            part, label, report.get("aircraft", 0))


def _resolve_general_map(dcs_path: str, *,
                         shipped: dict[str, frozenset[str]], label: str,
                         logger: logging.Logger, generator=None,
                         cancelled=None) -> dict[str, frozenset[str]]:
    """Resolve the general map for one installation: cache hit or regeneration.

    A generation failure keeps the previous cache (even stale) or *shipped* and never raises.
    """
    general_cache = general_cache_path(dcs_path)
    general_cached = read_cache(general_cache)
    general: dict[str, frozenset[str]] | None = None
    started = time.perf_counter()
    fingerprint_started = time.perf_counter()
    fingerprint = general_fingerprint(dcs_path, recompute=general_cached is None)
    fingerprint_s = time.perf_counter() - fingerprint_started
    if general_cached is not None and general_cached["fingerprint"] == fingerprint:
        general = dict(general_cached["aircraft"])
        logger.info(
            "Anticheat: allowed-weapons general cache hit for %s (%s) "
            "(fingerprint %.1f s): %d aircraft, %d weapons",
            label, dcs_path, fingerprint_s, len(general),
            sum(len(weapons) for weapons in general.values()))
    elif general_cache.exists() and general_cached is None:
        logger.warning("Anticheat: general allowed-weapons cache %s is unreadable; "
                       "regenerating", general_cache)
    if general is None:
        run_general = generator or build_allowlist
        try:
            allowlist, report = run_general(dcs_path)
            entry = {aircraft: sorted(weapons) for aircraft, weapons in sorted(allowlist.items())}
            written = _write_generation(general_cache, fingerprint, entry, cancelled,
                                        logger, label, "general")
            general = _normalize_aircraft(entry)
            if written:
                logger.info(
                    "Anticheat: allowed-weapons general regenerated for %s (%s) in %.1f s: "
                    "%d aircraft, %d weapons",
                    label, dcs_path, time.perf_counter() - started, len(entry),
                    sum(len(weapons) for weapons in entry.values()))
                _log_flyable_report(logger, "general", label, report)
        except Exception as exc:  # noqa: BLE001 - generation failure never raises
            logger.warning("Anticheat: general allowed-weapons regeneration failed for %s "
                           "(%s): %s", label, dcs_path, exc)
            if general_cached is not None:
                logger.warning("Anticheat: using previous general allowed-weapons cache "
                               "for %s (%s)", label, dcs_path)
                general = dict(general_cached["aircraft"])
            else:
                logger.info("Anticheat: using shipped matrix for %s: %d aircraft",
                            label, len(shipped))
                general = dict(shipped)
    return general


def resolve_general_allowlist(dcs_path: str | None, *,
                              fallback_path: str | Path | None = None,
                              label: str = "node",
                              log: logging.Logger | None = None,
                              generator=None, cancelled=None
                              ) -> dict[str, frozenset[str]]:
    """Resolve only the general map for one DCS installation; never raises.

    A cache hit or a regeneration logs its own INFO line with elapsed seconds. A failed
    generation logs a warning and returns the shipped fallback (or the previous cache).
    """
    logger = log or logging.getLogger(__name__)
    fallback = fallback_path or DEFAULT_ALLOWLIST_FILE
    shipped = _load_fallback(fallback, logger)
    if not dcs_path:
        logger.warning("Anticheat: node config has no DCS.installation path; "
                       "using shipped matrix: %d aircraft", len(shipped))
        return dict(shipped)
    dcs_path = os.path.expandvars(str(dcs_path))
    try:
        return _resolve_general_map(dcs_path, shipped=shipped,
                                    label=label, logger=logger, generator=generator,
                                    cancelled=cancelled)
    except Exception as exc:  # noqa: BLE001 - startup resolution never raises
        logger.warning("Anticheat: general allowed-weapons resolution failed for %s (%s): %s",
                       label, dcs_path, exc)
        return dict(shipped)


def resolve_allowlist(dcs_path: str | None = None, instance_home: str | None = None, *,
                      instance_name: str | None = None,
                      data_file: str | None = None, fallback_path: str | Path | None = None,
                      generate: bool = True, label: str = "",
                      log: logging.Logger | None = None,
                      generator=None, mod_generator=None,
                      warned: set[str] | None = None, cancelled=None
                      ) -> dict[str, frozenset[str]]:
    """The effective allowed-weapons matrix for one instance.

    The matrix is the general map (one DCS installation's ``CoreMods/aircraft`` and
    ``Mods/aircraft``, cached at ``<bot root>/.cache/anticheat/general/<install hash>/``)
    updated with the mod map (the instance's ``Mods/aircraft``, cached at
    ``<bot root>/.cache/anticheat/mods/<instance>/``). A mod typeName wins for its own
    aircraft type; shipped entries missing from the general map fill the gaps.

    * A configured ``data_file`` is loaded as-is.
    * With no DCS install or instance home the shipped fallback is used.
    * With *generate* false both cache files are read without a fingerprint pass; a missing
      part uses the shipped fallback (general) or an empty map (mod).
    * Otherwise each part whose stat-only fingerprint matches its cache is a hit; on a miss
      it is regenerated with lupa and its cache replaced atomically.
    * A failed part keeps that part's previous cache (even when stale) or falls back to the
      shipped map (general) or an empty map (mod), logs a warning and never raises.

    ``cancelled`` is a callable checked under each cache write lock: when it returns true the
    freshly generated map is not written and not logged as regenerated.

    Every part logs one line naming the source and counts, the merged matrix logs its own
    counts, and cache hit/regeneration lines include the elapsed seconds. ``warned`` is a
    per-server set of source keys already warned about: a repeated key logs at INFO instead.
    """
    logger = log or logging.getLogger(__name__)
    name = label or (instance_home or "instance")
    if data_file:
        aircraft = load_weapon_allowlist(str(data_file))
        logger.info("Anticheat: allowed-weapons data file for %s: %d aircraft, %d weapons (%s)",
                    name, len(aircraft), sum(len(weapons) for weapons in aircraft.values()),
                    data_file)
        return aircraft
    fallback = fallback_path or DEFAULT_ALLOWLIST_FILE
    if not dcs_path or not instance_home:
        aircraft = _load_fallback(fallback, logger)
        if not dcs_path:
            _log_source(logger, warned, "no_dcs_path", logging.WARNING,
                        "Anticheat: node configures no DCS installation path for %s; "
                        "using shipped matrix: %d aircraft", name, len(aircraft))
        else:
            _log_source(logger, warned, "no_instance_home", logging.WARNING,
                        "Anticheat: instance home unavailable for %s; "
                        "using shipped matrix: %d aircraft", name, len(aircraft))
        return aircraft

    started_all = time.perf_counter()
    dcs_path = os.path.expandvars(str(dcs_path))
    instance_home = os.path.expandvars(str(instance_home))
    mods_root = Path(instance_home) / "Mods" / "aircraft"
    instance_key = instance_name or Path(instance_home).name
    general_cache = general_cache_path(dcs_path)
    mod_cache = cache_path(instance_key)
    general_cached = read_cache(general_cache)
    mod_cached = read_cache(mod_cache)
    shipped = _load_fallback(fallback, logger)

    if not generate:
        if general_cached is not None:
            general = dict(general_cached["aircraft"])
            logger.info(
                "Anticheat: allowed-weapons general cached matrix for %s (%s): "
                "%d aircraft, %d weapons",
                name, dcs_path, len(general),
                sum(len(weapons) for weapons in general.values()))
        else:
            general = dict(shipped)
            logger.info(
                "Anticheat: allowed-weapons general cache missing for %s (%s); "
                "using shipped matrix: %d aircraft", name, dcs_path, len(general))
        if mod_cached is not None:
            mod = dict(mod_cached["aircraft"])
            logger.info("Anticheat: allowed-weapons mod map cached matrix for %s (%s): "
                        "%d mod aircraft", name, instance_home, len(mod))
        else:
            mod = {}
            logger.info("Anticheat: allowed-weapons mod map cache missing for %s (%s); "
                        "using 0 mod aircraft", name, instance_home)
        merged = dict(general)
        merged.update(mod)
        result = {aircraft: frozenset(weapons) for aircraft, weapons in merged.items()}
        logger.info(
            "Anticheat: allowed-weapons merged for %s in %.1f s: %d aircraft (%d mod), "
            "%d weapons", name, time.perf_counter() - started_all, len(result), len(mod),
            sum(len(weapons) for weapons in result.values()))
        return result

    # -- general map: CoreMods/aircraft and Mods/aircraft of one DCS installation ---------
    general = _resolve_general_map(dcs_path, shipped=shipped,
                                   label=name, logger=logger, generator=generator,
                                   cancelled=cancelled)

    # -- mod map: Mods/aircraft of one instance ------------------------------------------
    mod_fingerprint_started = time.perf_counter()
    mod_fingerprint = compute_mod_fingerprint(mods_root)
    mod_fingerprint_s = time.perf_counter() - mod_fingerprint_started
    mod: dict[str, frozenset[str]] | None = None
    if mod_cached is not None and mod_cached["fingerprint"] == mod_fingerprint:
        mod = dict(mod_cached["aircraft"])
        logger.info(
            "Anticheat: allowed-weapons mod map cache hit for %s (%s) "
            "(fingerprint %.1f s): %d mod aircraft",
            name, instance_home, mod_fingerprint_s, len(mod))
    else:
        started = time.perf_counter()
        if mod_cache.exists() and mod_cached is None:
            logger.warning("Anticheat: mod allowed-weapons cache %s is unreadable; "
                           "regenerating", mod_cache)
        try:
            mod_report = None
            if _iter_lua([mods_root]):
                run_mod = mod_generator or build_mod_allowlist
                allowlist, mod_report = run_mod(dcs_path, str(mods_root))
                entry = {aircraft: sorted(weapons)
                         for aircraft, weapons in sorted(allowlist.items())}
                empty = False
            else:
                entry = {}
                empty = True
            written = _write_generation(mod_cache, mod_fingerprint, entry, cancelled,
                                        logger, name, "mod")
            mod = _normalize_aircraft(entry)
            if written:
                logger.info(
                    "Anticheat: allowed-weapons mod map regenerated for %s (%s) in %.1f s: "
                    "%d mod aircraft%s",
                    name, instance_home, time.perf_counter() - started, len(entry),
                    " (no Mods/aircraft files)" if empty else "")
                _log_flyable_report(logger, "mod map", name, mod_report)
        except Exception as exc:  # noqa: BLE001 - generation failure never raises
            logger.warning("Anticheat: mod allowed-weapons regeneration failed for %s "
                           "(%s): %s", name, instance_home, exc)
            if mod_cached is not None:
                logger.warning("Anticheat: using previous mod allowed-weapons cache "
                               "for %s (%s)", name, instance_home)
                mod = dict(mod_cached["aircraft"])
            else:
                logger.info("Anticheat: using empty mod map for %s", name)
                mod = {}

    # -- merged matrix -------------------------------------------------------------------
    merged = dict(general)
    filled = 0
    for aircraft, weapons in shipped.items():
        if aircraft not in merged:
            merged[aircraft] = weapons
            filled += 1
    if filled:
        logger.info("Anticheat: shipped matrix filled %d aircraft missing from the general "
                    "map for %s", filled, name)
    merged.update(mod)
    result = {aircraft: frozenset(weapons) for aircraft, weapons in merged.items()}
    logger.info(
        "Anticheat: allowed-weapons merged for %s in %.1f s: %d aircraft (%d mod), "
        "%d weapons", name, time.perf_counter() - started_all, len(result), len(mod),
        sum(len(weapons) for weapons in result.values()))
    return result
