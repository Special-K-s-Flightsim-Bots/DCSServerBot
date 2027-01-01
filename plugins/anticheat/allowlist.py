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
* The general map also reads the MissionGenerator's shared ``pylons`` table from
  ``<dcs>/MissionEditor/data/MissionGenerator/GeneratorData/*.lua``: each aircraft type's
  standard loadout ``{pylonNumber = CLSID}`` is unioned into its allowed set.
* A ``declare_weapon`` table whose wsType name code is the engine placeholder
  (``WSTYPE_PLACEHOLDER``, non-numeric) binds a legacy wsTypes identifier code to that weapon's
  typeName when no weapon declared the numeric code, exactly one placeholder weapon name
  extends the identifier, and the weapon name (or its ``display_name_short`` backed by a DCS
  weapon encyclopedia entry) matches the identifier; a rack loadout borrowing the legacy code
  then resolves to the live weapon typeName instead of the wsTypes identifier.
* The general map also generates from the stock MissionEditor presets under
  ``<dcs>/MissionEditor/data/scripts/UnitPayloads/*.lua`` (shipped by every DCS installation,
  including the dedicated server): each file yields its ``unitType`` and its
  ``payloads[].pylons[].CLSID`` list. A type already resolved from module data keeps the module
  set and joins the stock preset's CLSIDs (the preset is shipped for the same aircraft by the
  same installation); the presets fill a gap or add a type that has no module Lua at all.
  The MissionGenerator ``pylons`` table and the weapon encyclopedia directory are also part of
  the general fingerprint.
* A preset-only type whose name extends a module-derived type by a short variant suffix
  (``Su-25T``/``Su-25TM`` over ``Su-25``) inherits the base type's module station weapons: DCS
  shares the airframe's station table with every flyable variant, so a weapon the base module
  declares (``weapons.nurs.S-25-O`` from the Su-25 ``{S_25_O}`` station) is allowed on the
  variant even when no variant preset lists it; the variant is kept as its own type.
* A DCS unit-database station table read at runtime from the hook's ``db`` global supplies every
  aircraft type's complete station allowed list (``db.Units.*.*[..].Pylons[].Launchers[].CLSID``):
  the stock presets are rearm menus only and can omit a station a player can still load (e.g.
  ``{S_25_O}`` on the Su-33), while the unit database is the engine's own allowlist. The runtime
  map is persisted per general fingerprint and unioned into each aircraft's allowed set; its
  CLSIDs resolve through the same loadout and runtime maps as any other reference.
* A coverage sweep compares every DCS-declared (aircraft, CLSID) reference from all sources
  (module station tables, module and stock presets, MissionGenerator ``pylons``, the runtime
  station map) against the generated matrix: a pair that resolves to a weapon typeName but is
  missing from the matrix is a ``gap`` (reported, never guessed), and an unresolved CLSID that
  DCS did not report as a known non-weapon is ``unknown``.
* A preset-only type is a MissionEditor display-name alias when at least 80 % of its resolved
  weapon set is already allowed on a module-derived type (subset included); such an alias is
  dropped instead of written as a second key. The Flaming Cliffs flyable types whose presets are
  their only allowlist source (``PRESET_ONLY_KEEP``) are kept even when another module type
  shares their weapons, because their ``unitType`` is their internal typeName.
* Deprecated CLSID aliases are followed: each loaded module file's simple string constants
  (``local Name = "value"``) and table entries ``["{old}"] = Name`` yield old -> new CLSID
  edges, followed transitively (bounded, cycle-safe) before the loadout map is consulted.
* The allowed set of an aircraft is the union of its station CLSIDs and its preset CLSIDs.
* A CLSID is kept only when it resolves to a weapon typeName; everything else is reported as
  unresolved and never written, per aircraft and per file. An aircraft whose resolved set is
  empty is dropped from the written matrix entirely, so it stays unknown to the detector
  instead of flagging everything.
* A generation with unresolved CLSID references logs one WARNING naming the count, the top
  files and the skipped files. CLSIDs DCS's runtime API reported without a wsType (known
  non-weapons: racks, tanks, pods, adapters) stay in the raw unresolved list and cache but are
  excluded from that count: the warning line names how many non-weapon references were ignored.
* A Lua file that evaluates without declaring an aircraft is not a skipped file; only a file
  that raises is listed as skipped. A file whose only ``add_aircraft`` mention is inside a
  comment is not scanned as an aircraft declaration.
* Every aircraft type that resolves to at least one weapon is written; there is no flyable
  filter (a dedicated server install does not carry the stock flyable module entries).
* A general generation with 0 aircraft is a failure: its result is never written and never
  replaces the previous cache. A general cache file whose aircraft map is empty is treated as
  missing, so a poisoned cache is regenerated.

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
Each cache stores ``{"fingerprint": ..., "aircraft": {...}, "unresolved": [...],
"runtime_clsids": [...], "non_weapon_clsids": [...]}``; a fingerprint covers every
generation input file (path, size and mtime), the roots themselves, the general map's
MissionEditor preset directory and ``Scripts/Database/wsTypes.lua``. The fingerprint is
stat-only: it never reads file content.

The generator report carries the unique ``unresolved`` CLSID list. CLSIDs DCS's runtime API
answers are persisted at ``<bot root>/.cache/anticheat/dcs_clsid_weapons.json`` keyed by the
general fingerprint (CLSID -> typeName); CLSIDs DCS reports without a wsType are persisted at
``<bot root>/.cache/anticheat/dcs_clsid_nonweapons.json`` (fingerprint -> sorted CLSIDs). A
generation applies the runtime map as an extra resolve step before the empty guard; a cache
whose ``runtime_clsids`` or ``non_weapon_clsids`` differ from the stored maps for its
``unresolved`` list is regenerated.
"""
from __future__ import annotations

import hashlib
import inspect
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
RUNTIME_WEAPONS_FILENAME = "dcs_clsid_weapons.json"
RUNTIME_NONWEAPON_FILENAME = "dcs_clsid_nonweapons.json"
AIRCRAFT_STATIONS_FILENAME = "dcs_aircraft_stations.json"
# CLSIDs requested from DCS per acResolveClsids command and per mission at most.
RUNTIME_CLSID_BATCH_SIZE = 250
RUNTIME_CLSID_LIMIT = 4000
# Source label for station CLSIDs that came from the runtime DCS unit database.
STATION_SOURCE = "dcs-unitdb"
# Examples carried by the generation coverage report per gap and unknown class.
COVERAGE_EXAMPLES = 20
GENERAL_CACHE_SUBDIR = ("general",)
MODS_CACHE_SUBDIR = ("mods",)
STOCK_PRESET_SUBDIR = ("MissionEditor", "data", "scripts", "UnitPayloads")
GENERATOR_DATA_SUBDIR = ("MissionEditor", "data", "MissionGenerator", "GeneratorData")
ENC_WEAPON_SUBDIR = ("MissionEditor", "data", "scripts", "Enc", "Weapon")
_PYLONS_ASSIGN_RE = re.compile(r"^\s*pylons\s*=", re.MULTILINE)
_ENC_LOCALE_RE = re.compile(r"_(ru|cn|cs|de|es|fr|ko)$")
# Aircraft types whose stock rearm presets are called out in the generation report.
FC_TYPES = ("Su-27", "Su-33", "F-15C", "MiG-29S", "J-11A")
# Flaming Cliffs flyable typeNames without module Lua on a dedicated server: their stock preset
# unitType is the player-reported internal typeName and must survive the duplicate check.
PRESET_ONLY_KEEP = frozenset({
    "F-15C", "Mi-8MT", "MiG-29A", "MiG-29G", "MiG-29S",
    "Su-25T", "Su-27", "Su-33", "UH-1H",
})
# Minimum share of a preset-only type's resolved weapons that must already be allowed on one
# module-derived type for the preset to count as a display-name duplicate.
PRESET_DUPLICATE_SHARE = 0.8
# A variant suffix after a module-derived type name (Su-25T, Su-25TM); longer names are not
# treated as airframe variants.
_VARIANT_SUFFIX_RE = re.compile(r"^[A-Za-z0-9]{1,4}$")
BOT_ROOT = Path(__file__).resolve().parents[2]
# Maximum deprecated-CLSID alias hops followed for one station reference.
MAX_ALIAS_HOPS = 16
_CONSTANT_ASSIGN_RE = re.compile(
    r"""^[ \t]*local[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*(?:"([^"\r\n]*)"|'([^'\r\n]*)')""",
    re.MULTILINE)
_CLSID_ALIAS_RE = re.compile(
    r"""\[\s*(["'])(\{[^"'\r\n]*\})\1\s*\]\s*=\s*([A-Za-z_][A-Za-z0-9_]*)""")


def stock_presets_root(dcs_path: str) -> Path:
    """The stock MissionEditor UnitPayloads directory of one DCS installation."""
    return Path(dcs_path).joinpath(*STOCK_PRESET_SUBDIR)


def generator_data_root(dcs_path: str) -> Path:
    """The MissionGenerator data directory holding the shared per-aircraft ``pylons`` table."""
    return Path(dcs_path).joinpath(*GENERATOR_DATA_SUBDIR)


def enc_weapon_root(dcs_path: str) -> Path:
    """The MissionEditor weapon encyclopedia directory; one ``<weapon typeName>.txt`` per weapon."""
    return Path(dcs_path).joinpath(*ENC_WEAPON_SUBDIR)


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
require = function() return __permissive end
dofile = function() return nil end
"""

LUA_WEAPON_CAPTURE = r"""
__weapon_map = {}
__type_by_id = {}
__loadouts = {}
__loadout_ws = {}
__declared_codes = {}
__placeholder_weapons = {}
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
    __declared_codes[w[2] .. ':' .. code] = true
    local k = w[2] .. ':' .. w[3] .. ':' .. code
    local byid = __type_by_id[k]
    if not byid then byid = {}; __type_by_id[k] = byid end
    if #byid == 0 then byid[1] = tn
    elseif byid[#byid] ~= tn then byid[#byid + 1] = tn end
  elseif type(w[4]) ~= 'number' and type(w[2]) == 'number' then
    -- WSTYPE_PLACEHOLDER weapon: record it so a legacy wsTypes identifier can bind to it.
    __placeholder_weapons[#__placeholder_weapons + 1] = {
      type_name = tn,
      name = t.name,
      short = (type(t.display_name_short) == 'string') and t.display_name_short or '',
      prefix = w[2]
    }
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
    if type(ws) == 'string' then
      __loadouts[clsid] = ws
      __loadout_ws[clsid] = attr[2] .. ':' .. attr[4]
      return
    end
  end
end
__apply_ws_name_bindings = function(bindings)
  for clsid, key in pairs(__loadout_ws) do
    local tn = bindings[key]
    if tn then __loadouts[clsid] = tn end
  end
  for key, tn in pairs(bindings) do
    __type_by_id['ws:' .. key] = tn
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
function copyTable(target, src)
  if type(target) ~= 'table' or type(src) ~= 'table' then return target end
  for k, v in pairs(src) do
    if type(v) == 'table' then
      target[k] = {}
      copyTable(target[k], v)
    else
      target[k] = v
    end
  end
  return target
end
function createTableCopy(source)
  local target = {}
  copyTable(target, source)
  return target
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
function copyTable(target, src)
  if type(target) ~= 'table' or type(src) ~= 'table' then return target end
  for k, v in pairs(src) do
    if type(v) == 'table' then
      target[k] = {}
      copyTable(target[k], v)
    else
      target[k] = v
    end
  end
  return target
end
function createTableCopy(source)
  local target = {}
  copyTable(target, source)
  return target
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
function __preset_data(source, name)
  local fn = loadstring(source, name)
  if not fn then return nil, {} end
  local ok, result = pcall(fn)
  if not ok or type(result) ~= 'table' then return nil, {} end
  local unit = result.unitType
  if type(unit) ~= 'string' or unit == '' then unit = nil end
  local found = {}
  local payloads = result.payloads
  if type(payloads) == 'table' then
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
  end
  return unit, found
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


def _collect_clsid_aliases(source: str, aliases: dict[str, str]) -> None:
    """Add deprecated-CLSID -> current-CLSID edges found in one loaded Lua source.

    Constants are simple ``local Name = "value"`` assignments; an edge is a table entry
    ``["{old}"] = Name`` whose value names one of those constants. A later file overwrites an
    earlier edge for the same old CLSID; self-edges are ignored.
    """
    constants: dict[str, str] = {}
    for match in _CONSTANT_ASSIGN_RE.finditer(source):
        value = match.group(2) if match.group(2) is not None else match.group(3)
        constants[match.group(1)] = value
    if not constants:
        return
    for match in _CLSID_ALIAS_RE.finditer(source):
        key = match.group(2)
        target = constants.get(match.group(3))
        if target and target != key:
            aliases[key] = target


def _type_name_key(value: str) -> str:
    """Case- and punctuation-insensitive key for wsTypes identifiers and weapon names."""
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _enc_weapon_names(dcs_path: str) -> set[str]:
    """The weapon encyclopedia entry names; one ``<weapon typeName>.txt`` per live DCS weapon."""
    root = enc_weapon_root(dcs_path)
    if not root.is_dir():
        return set()
    return {path.stem for path in root.glob("*.txt")
            if not _ENC_LOCALE_RE.search(path.stem)}


def _lua_placeholder_weapons(g) -> list[dict]:
    """The placeholder-code weapon declarations captured by ``LUA_WEAPON_CAPTURE``."""
    raw = g["__placeholder_weapons"]
    if raw is None:
        return []
    try:
        count = len(raw)
    except TypeError:
        return []
    result: list[dict] = []
    for index in range(1, count + 1):
        item = raw[index]
        if item is None or item["name"] is None or item["type_name"] is None:
            continue
        short = item["short"]
        result.append({
            "name": str(item["name"]),
            "short": str(short) if short is not None else "",
            "prefix": int(item["prefix"]),
            "type_name": str(item["type_name"]),
        })
    return result


def _lua_declared_codes(g) -> set[str]:
    """The ``<prefix>:<code>`` keys of weapons declared with a numeric wsType name code."""
    raw = g["__declared_codes"]
    if raw is None:
        return set()
    return {str(key) for key in raw.keys()}


def _ws_name_bindings(placeholders: list[dict], declared_codes: set[str],
                      section_map: dict[tuple[int, int], str],
                      enc_names: set[str]) -> dict[str, str]:
    """Legacy wsTypes identifier -> declared weapon typeName bindings.

    A ``WSTYPE_PLACEHOLDER`` weapon has no numeric wsType name code; a rack loadout that
    borrows the legacy identifier code would otherwise resolve to the wsTypes identifier name
    instead of the live weapon's typeName. An identifier is bound only when no weapon declared
    that numeric code, exactly one placeholder weapon name extends the identifier, and either
    the weapon name equals the identifier or its ``display_name_short`` equals the identifier
    and DCS's weapon encyclopedia names the weapon by that name.
    """
    by_prefix: dict[int, list[dict]] = {}
    for item in placeholders:
        by_prefix.setdefault(item["prefix"], []).append(item)
    bindings: dict[str, str] = {}
    for (prefix, code), identifier in section_map.items():
        segment = PREFIX_BY_WS_TYPE.get(prefix)
        if not segment:
            continue
        key = "%d:%d" % (prefix, code)
        if key in declared_codes:
            continue
        identifier_key = _type_name_key(identifier)
        family = [item for item in by_prefix.get(prefix, [])
                  if _type_name_key(item["name"]).startswith(identifier_key)]
        if len(family) != 1:
            continue
        weapon = family[0]
        name_key = _type_name_key(weapon["name"])
        short_key = _type_name_key(weapon["short"])
        if (name_key == identifier_key
                or (short_key == identifier_key and weapon["name"] in enc_names)):
            bindings[key] = "weapons.%s.%s" % (segment, weapon["name"])
    return bindings


def _build_loadouts(dcs_path: str, roots: list[Path], runtime, g,
                    skipped: list[dict],
                    aliases: dict[str, str] | None = None,
                    section_map: dict[tuple[int, int], str] | None = None
                    ) -> dict[str, str]:
    core = Path(dcs_path) / "CoreMods" / "aircraft"
    primary = core if core in roots or not roots else roots[0]
    weapon_pack = primary / "AircraftWeaponPack"
    if aliases is None:
        aliases = {}

    def run(path: Path, module_root: Path) -> None:
        rel = _rel(path, dcs_path)
        source = path.read_text(encoding="utf-8", errors="replace")
        g["current_mod_path"] = str(module_root)
        g["__DCS_VERSION__"] = "0"
        try:
            _load_chunk(runtime, source, path.name)
        except Exception as exc:  # noqa: BLE001 - a module that does not evaluate is skipped
            skipped.append({"file": rel, "reason": str(exc).splitlines()[0][:200]})
            return
        _collect_clsid_aliases(source, aliases)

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
    if section_map is None:
        section_map = _ws_section_map(dcs_path)
    bindings = _ws_name_bindings(_lua_placeholder_weapons(g), _lua_declared_codes(g),
                                 section_map, _enc_weapon_names(dcs_path))
    if bindings:
        runtime.execute("__ws_name_bindings = {}")
        target = g["__ws_name_bindings"]
        for key, type_name in bindings.items():
            target[key] = type_name
        g["__apply_ws_name_bindings"](target)
    return {key: value for key, value in g["__loadouts"].items()}


def _scan_aircraft_file(path: Path, module_root: Path) -> dict[str, set[str]]:
    """Execute one Lua file; return its aircraft stations."""
    runtime, g = _lua_open_for_aircraft()
    runtime.execute(LUA_AIRCRAFT_CAPTURE)
    g["current_mod_path"] = str(module_root)
    source = path.read_text(encoding="utf-8", errors="replace")
    _load_chunk(runtime, source, path.name)
    return {str(name): {str(clsid) for clsid in clsids}
            for name, clsids in g["__aircraft"].items()}


def _lua_open_for_aircraft():
    """Lua runtime with no wsTypes constants: only the prelude is needed for stations."""
    runtime = _lua51().LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(LUA_PRELUDE)
    return runtime, runtime.globals()


def _scan_preset_file(path: Path) -> tuple[str, set[str]]:
    """Execute one payload preset file and return its (unitType, station CLSIDs).

    A file whose table has no ``unitType`` falls back to its filename stem.
    """
    runtime, g = _lua_open_for_aircraft()
    runtime.execute(LUA_PRESET_CAPTURE)
    source = path.read_text(encoding="utf-8", errors="replace")
    unit_type, found = g["__preset_data"](source, path.name)
    name = str(unit_type) if unit_type else path.stem
    return name, {str(clsid) for clsid in found.values()}


class _UnresolvedTracker:
    """Unresolved CLSID references of one generation, per aircraft and per source file."""

    def __init__(self) -> None:
        self.total = 0
        self.by_aircraft: dict[str, set[str]] = {}
        self.by_file: dict[str, set[str]] = {}
        self.clsid_counts: dict[str, int] = {}

    def add(self, aircraft: str, clsid: str, source_file: str) -> None:
        self.total += 1
        self.clsid_counts[clsid] = self.clsid_counts.get(clsid, 0) + 1
        self.by_aircraft.setdefault(aircraft, set()).add(clsid)
        self.by_file.setdefault(source_file, set()).add(clsid)


def _has_active_add_aircraft(source: str) -> bool:
    """True when *source* calls add_aircraft outside a Lua comment."""
    stripped = re.sub(r"--\[(=*)\[.*?\]\1\]", "", source, flags=re.S)
    stripped = re.sub(r"--[^\n]*", "", stripped)
    return re.search(r"\badd_aircraft\s*\(", stripped) is not None


def _scan_root(root: Path, dcs_path: str, resolve, static_resolve, skipped: list[dict],
               unresolved: _UnresolvedTracker,
               declared: dict[str, dict[str, str]] | None = None) -> dict[str, set[str]]:
    found_aircraft: dict[str, set[str]] = {}
    station_modules = [
        child for child in sorted(root.iterdir())
        if child.is_dir() and child.name != "AircraftWeaponPack"
    ] if root.is_dir() else []

    def record(aircraft: str, clsid: str, source_file: str) -> None:
        if declared is None:
            return
        declared.setdefault(aircraft, {}).setdefault(clsid, source_file)

    def collect_aircraft(found: dict[str, set[str]], module_root: Path,
                         source_file: str) -> None:
        for name, clsids in found.items():
            allowed = found_aircraft.setdefault(name, set())
            for clsid in clsids:
                record(name, clsid, source_file)
                type_name = resolve(clsid)
                if type_name:
                    allowed.add(type_name)
                if static_resolve(clsid) is None:
                    unresolved.add(name, clsid, source_file)
            preset = module_root / "UnitPayloads" / f"{name}.lua"
            if not preset.is_file():
                continue
            try:
                _preset_type, preset_clsids = _scan_preset_file(preset)
            except Exception as exc:  # noqa: BLE001 - a preset that does not evaluate is skipped
                skipped.append({"file": _rel(preset, dcs_path),
                                "reason": str(exc).splitlines()[0][:200]})
                continue
            for clsid in preset_clsids:
                record(name, clsid, _rel(preset, dcs_path))
                type_name = resolve(clsid)
                if type_name:
                    allowed.add(type_name)
                if static_resolve(clsid) is None:
                    unresolved.add(name, clsid, _rel(preset, dcs_path))

    for module_root in station_modules:
        entry = module_root / "entry.lua"
        scanned = False
        if entry.is_file():
            try:
                found = _scan_aircraft_file(entry, module_root)
            except Exception as exc:  # noqa: BLE001 - a module that does not evaluate is skipped
                skipped.append({"file": _rel(entry, dcs_path),
                                "reason": str(exc).splitlines()[0][:200]})
                found = {}
            if found:
                collect_aircraft(found, module_root, _rel(entry, dcs_path))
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
            if not _has_active_add_aircraft(source) or ("pylon" not in source
                                                        and "Pylons" not in source):
                continue
            try:
                found = _scan_aircraft_file(path, module_root)
            except Exception as exc:  # noqa: BLE001 - a module that does not evaluate is skipped
                skipped.append({"file": _rel(path, dcs_path),
                                "reason": str(exc).splitlines()[0][:200]})
                continue
            if found:
                collect_aircraft(found, module_root, _rel(path, dcs_path))
    return found_aircraft


def _preset_duplicates_module_type(resolved: set[str],
                                   module_sets: dict[str, set[str]]) -> bool:
    """True when *resolved* is mostly contained in one module-derived type's weapon set."""
    if not resolved:
        return False
    for module_weapons in module_sets.values():
        if len(resolved & module_weapons) / len(resolved) >= PRESET_DUPLICATE_SHARE:
            return True
    return False


def _variant_base(type_name: str, module_sets: dict[str, set[str]]) -> str | None:
    """The longest module-derived type whose name *type_name* extends by a short variant suffix."""
    best: str | None = None
    for base in module_sets:
        if type_name == base or not type_name.startswith(base):
            continue
        if not _VARIANT_SUFFIX_RE.match(type_name[len(base):]):
            continue
        if best is None or len(base) > len(best):
            best = base
    return best


def _scan_stock_presets(dcs_path: str, result: dict[str, set[str]], resolve,
                        static_resolve, skipped: list[dict],
                        unresolved: _UnresolvedTracker,
                        module_types: set[str],
                        declared: dict[str, dict[str, str]] | None = None
                        ) -> tuple[list[str], dict[str, str]]:
    """Fill aircraft types from ``<dcs>/MissionEditor/data/scripts/UnitPayloads/*.lua``.

    A type that module data already resolved keeps its module set and gains the stock preset's
    stores (the preset is shipped for the same aircraft by the same installation); a type with
    no module-derived weapons takes the preset set. A preset-only
    variant of a module-derived type (a short suffix after the base name) also inherits the
    base type's module station weapons and is kept as a type of its own (not a display-name
    alias). A new preset-only type whose resolved weapons are largely contained in a
    module-derived type's set is treated as a display-name alias and dropped; returns the dropped
    type names and the inherited ``{type: base}`` map.
    """
    root = stock_presets_root(dcs_path)
    if not root.is_dir():
        return [], {}
    module_sets = {name: set(weapons) for name, weapons in result.items()
                   if name in module_types and weapons}
    dropped: list[str] = []
    inherited: dict[str, str] = {}
    for path in sorted(root.glob("*.lua")):
        rel = _rel(path, dcs_path)
        try:
            type_name, preset_clsids = _scan_preset_file(path)
        except Exception as exc:  # noqa: BLE001 - a preset that does not evaluate is skipped
            skipped.append({"file": rel, "reason": str(exc).splitlines()[0][:200]})
            continue
        resolved: set[str] = set()
        unresolved_clsids: list[str] = []
        for clsid in preset_clsids:
            if declared is not None:
                declared.setdefault(type_name, {}).setdefault(clsid, rel)
            type_name_resolved = resolve(clsid)
            if type_name_resolved:
                resolved.add(type_name_resolved)
            elif static_resolve(clsid) is None:
                unresolved_clsids.append(clsid)
        if result.get(type_name):
            # A module-derived type keeps its module set and also gains the stock preset's
            # stores: the preset is shipped for the same aircraft by the same installation, so
            # a store it lists is allowed on the module type too.
            result[type_name].update(resolved)
            for clsid in unresolved_clsids:
                unresolved.add(type_name, clsid, rel)
            continue
        base_name = _variant_base(type_name, module_sets)
        if base_name:
            resolved.update(module_sets[base_name])
            inherited[type_name] = base_name
        if (type_name not in PRESET_ONLY_KEEP and base_name is None
                and _preset_duplicates_module_type(resolved, module_sets)):
            dropped.append(type_name)
            inherited.pop(type_name, None)
            continue
        for clsid in unresolved_clsids:
            unresolved.add(type_name, clsid, rel)
        result[type_name] = resolved
    return sorted(dropped), inherited


def _scan_generator_pylons(dcs_path: str, skipped: list[dict]) -> dict[str, dict[str, str]]:
    """Per-aircraft CLSID references from MissionGenerator's shared ``pylons`` table(s).

    Each GeneratorData Lua file that assigns a global ``pylons`` table is executed in the
    aircraft sandbox; the table maps an aircraft typeName to ``{pylonNumber = CLSID}`` (the
    mission generator's standard loadout per aircraft). Returns ``{aircraft: {clsid: file}}``.
    """
    root = generator_data_root(dcs_path)
    if not root.is_dir():
        return {}
    result: dict[str, dict[str, str]] = {}
    for path in sorted(root.glob("*.lua")):
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not _PYLONS_ASSIGN_RE.search(source):
            continue
        rel = _rel(path, dcs_path)
        try:
            runtime, g = _lua_open_for_aircraft()
            _load_chunk(runtime, source, path.name)
            table = g["pylons"]
            if table is None:
                continue
            for aircraft in table.keys():
                entries = table[aircraft]
                if not isinstance(aircraft, str) or not aircraft or entries is None:
                    continue
                target = result.setdefault(aircraft, {})
                for pylon in entries.keys():
                    clsid = entries[pylon]
                    if isinstance(clsid, str) and clsid:
                        target.setdefault(clsid, rel)
        except Exception as exc:  # noqa: BLE001 - a generator file that does not evaluate is skipped
            skipped.append({"file": rel, "reason": str(exc).splitlines()[0][:200]})
    return result


def _merge_generator_pylons(dcs_path: str, result: dict[str, set[str]], resolve,
                            static_resolve, skipped: list[dict],
                            unresolved: _UnresolvedTracker,
                            declared: dict[str, dict[str, str]] | None = None) -> None:
    """Union the MissionGenerator ``pylons`` CLSIDs into every aircraft's allowed set."""
    for aircraft, clsids in sorted(_scan_generator_pylons(dcs_path, skipped).items()):
        allowed = result.setdefault(aircraft, set())
        for clsid, source_file in sorted(clsids.items()):
            if declared is not None:
                declared.setdefault(aircraft, {}).setdefault(clsid, source_file)
            type_name = resolve(clsid)
            if type_name:
                allowed.add(type_name)
            if static_resolve(clsid) is None:
                unresolved.add(aircraft, clsid, source_file)


def _merge_aircraft_stations(station_map: dict[str, list[str]] | None,
                             result: dict[str, set[str]], resolve, static_resolve,
                             unresolved: _UnresolvedTracker,
                             declared: dict[str, dict[str, str]] | None = None
                             ) -> int:
    """Union the DCS unit-database station CLSIDs into every listed aircraft's allowed set.

    Returns the number of aircraft types that received at least one resolved station weapon.
    """
    if not isinstance(station_map, dict):
        return 0
    merged = 0
    for aircraft in sorted(station_map):
        clsids = station_map.get(aircraft)
        if not isinstance(aircraft, str) or not aircraft or not isinstance(clsids, (list, tuple)):
            continue
        allowed = result.setdefault(aircraft, set())
        had_weapon = False
        for clsid in clsids:
            if not isinstance(clsid, str) or not clsid:
                continue
            if declared is not None:
                declared.setdefault(aircraft, {}).setdefault(clsid, STATION_SOURCE)
            type_name = resolve(clsid)
            if type_name:
                allowed.add(type_name)
                had_weapon = True
            if static_resolve(clsid) is None:
                unresolved.add(aircraft, clsid, STATION_SOURCE)
        if had_weapon:
            merged += 1
    return merged


def _coverage_report(declared: dict[str, dict[str, str]], allowlist: dict[str, list[str]],
                     resolve, non_weapon_clsids: set[str], dropped_aircraft: set[str]
                     ) -> dict:
    """Compare every declared (aircraft, CLSID) reference against the generated matrix.

    A reference whose CLSID resolves to a weapon typeName but is absent from its aircraft's
    allowed set (or whose aircraft is absent from the matrix without being a deliberate drop) is
    a coverage ``gap``. A reference whose CLSID resolves to no typeName and is not a known
    non-weapon at runtime is ``unknown``.
    """
    declared_refs = 0
    resolved_refs = 0
    gaps: list[dict] = []
    unknown: list[dict] = []
    dropped_refs = 0
    for aircraft in sorted(declared):
        clsids = declared[aircraft]
        allowed = set(allowlist.get(aircraft, ()))
        for clsid in sorted(clsids):
            declared_refs += 1
            weapon = resolve(clsid)
            if not weapon:
                if clsid not in non_weapon_clsids:
                    unknown.append({"aircraft": aircraft, "clsid": clsid,
                                    "source": clsids[clsid]})
                continue
            resolved_refs += 1
            if aircraft in dropped_aircraft:
                dropped_refs += 1
                continue
            if aircraft not in allowlist:
                gaps.append({"aircraft": aircraft, "clsid": clsid, "weapon": weapon,
                             "source": clsids[clsid], "reason": "aircraft missing from matrix"})
                continue
            if weapon not in allowed:
                gaps.append({"aircraft": aircraft, "clsid": clsid, "weapon": weapon,
                             "source": clsids[clsid], "reason": "weapon missing for aircraft"})
    return {
        "declared_references": declared_refs,
        "resolved_references": resolved_refs,
        "dropped_aircraft_references": dropped_refs,
        "gaps": len(gaps),
        "gap_count": len(gaps),
        "gap_examples": gaps[:COVERAGE_EXAMPLES],
        "unknown": len(unknown),
        "unknown_count": len(unknown),
        "unknown_examples": unknown[:COVERAGE_EXAMPLES],
    }


def _generate(dcs_path: str, loadout_roots: list[Path], scan_roots: list[Path],
              *, stock_presets: bool = False, runtime_map: dict[str, str] | None = None,
              non_weapon_clsids: set[str] | None = None,
              station_map: dict[str, list[str]] | None = None
              ) -> tuple[dict[str, list[str]], dict]:
    """Run the Lua generation over *loadout_roots* and scan aircraft in *scan_roots*.

    With *stock_presets* the install's MissionEditor UnitPayloads directory also fills aircraft
    types that the module roots did not resolve. An aircraft whose resolved allowed set is
    empty is dropped from the result. *runtime_map* (CLSID -> typeName from DCS's runtime
    API) is consulted for every CLSID the offline data leaves unresolved before the empty
    guard. *non_weapon_clsids* are CLSIDs DCS reports without a wsType: they stay in the raw
    unresolved list and cached map, but are excluded from the unresolved warning count.
    *station_map* is the DCS unit-database station table (aircraft typeName -> allowed CLSIDs)
    reported by the runtime hook; every CLSID is unioned into that aircraft's allowed set.
    """
    dcs_path = str(Path(dcs_path))
    skipped: list[dict] = []
    declared: dict[str, dict[str, str]] = {}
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

    aliases: dict[str, str] = {}
    loadouts = _build_loadouts(dcs_path, loadout_roots, runtime, g, skipped, aliases,
                               section_map)

    def _direct_resolve(clsid: str) -> str | None:
        found = loadouts.get(clsid)
        if found:
            return found
        return g["__resolve_token"](clsid)

    def static_resolve(clsid: str) -> str | None:
        current = clsid
        seen: set[str] = set()
        for _ in range(MAX_ALIAS_HOPS + 1):
            if current in seen:
                return None
            seen.add(current)
            found = _direct_resolve(current)
            if found:
                return found
            target = aliases.get(current)
            if not target:
                return None
            current = target
        return None

    runtime_lookup = runtime_map if isinstance(runtime_map, dict) else {}
    non_weapon_lookup = set(non_weapon_clsids) if non_weapon_clsids else set()

    def resolve(clsid: str) -> str | None:
        found = static_resolve(clsid)
        if found:
            return found
        current = clsid
        seen: set[str] = set()
        for _ in range(MAX_ALIAS_HOPS + 1):
            if current in seen:
                return None
            seen.add(current)
            found = runtime_lookup.get(current)
            if found:
                return found
            target = aliases.get(current)
            if not target:
                return None
            current = target
        return None

    result: dict[str, set[str]] = {}
    unresolved = _UnresolvedTracker()
    mod_aircraft = 0
    for root in scan_roots:
        root_aircraft = _scan_root(root, dcs_path, resolve, static_resolve, skipped, unresolved,
                                   declared)
        result.update(root_aircraft)
        if root != core_root:
            mod_aircraft += len(root_aircraft)
    preset_dropped: list[str] = []
    inherited_variants: dict[str, str] = {}
    station_aircraft = 0
    station_clsids = 0
    if stock_presets:
        preset_dropped, inherited_variants = _scan_stock_presets(
            dcs_path, result, resolve, static_resolve, skipped, unresolved, set(result),
            declared)
        _merge_generator_pylons(dcs_path, result, resolve, static_resolve, skipped,
                                unresolved, declared)
        if isinstance(station_map, dict):
            station_clsids = sum(len(clsids) for clsids in station_map.values()
                                 if isinstance(clsids, (list, tuple)))
            station_aircraft = _merge_aircraft_stations(station_map, result, resolve,
                                                        static_resolve, unresolved, declared)

    empty_dropped = sorted(name for name, weapons in result.items() if not weapons)
    if empty_dropped:
        result = {name: weapons for name, weapons in result.items() if weapons}
    allowlist = {name: sorted(weapons) for name, weapons in sorted(result.items())}
    unique_unresolved = sorted({clsid for clsids in unresolved.by_aircraft.values()
                                for clsid in clsids})
    runtime_resolved_clsids = sorted(clsid for clsid in unique_unresolved
                                     if clsid in runtime_lookup)
    ignored_non_weapon = non_weapon_lookup - set(runtime_lookup)
    non_weapon_resolved_clsids = sorted(clsid for clsid in unique_unresolved
                                        if clsid in ignored_non_weapon)
    weapon_reference_count = sum(count for clsid, count
                                 in unresolved.clsid_counts.items()
                                 if clsid not in ignored_non_weapon)
    non_weapon_reference_count = sum(count for clsid, count
                                     in unresolved.clsid_counts.items()
                                     if clsid in ignored_non_weapon)
    coverage = _coverage_report(declared, allowlist, resolve, non_weapon_lookup,
                                set(preset_dropped) | set(empty_dropped))
    report = {
        "aircraft": len(allowlist),
        "mod_aircraft": mod_aircraft,
        "weapons_total": sum(len(weapons) for weapons in allowlist.values()),
        "loadouts": len(loadouts),
        "unresolved_clsids": unresolved.total,
        "unresolved_weapon_clsids": weapon_reference_count,
        "unresolved_non_weapon": non_weapon_reference_count,
        "known_non_weapon_clsids": len(non_weapon_resolved_clsids),
        "non_weapon_clsids": non_weapon_resolved_clsids,
        "unresolved": unique_unresolved,
        "runtime_resolved": len(runtime_resolved_clsids),
        "runtime_resolved_clsids": runtime_resolved_clsids,
        "unresolved_per_aircraft": {
            name: len(clsids) for name, clsids in sorted(unresolved.by_aircraft.items())},
        "unresolved_clsids_by_aircraft": {
            name: sorted(clsids) for name, clsids in sorted(unresolved.by_aircraft.items())},
        "unresolved_by_file": {
            name: len(clsids) for name, clsids in sorted(unresolved.by_file.items())},
        "empty_dropped": len(empty_dropped),
        "empty_dropped_aircraft": empty_dropped,
        "preset_dropped": len(preset_dropped),
        "preset_dropped_aircraft": preset_dropped,
        "variant_inherited": dict(sorted(inherited_variants.items())),
        "station_aircraft": station_aircraft,
        "station_clsids": station_clsids,
        "coverage": coverage,
        "per_aircraft": {name: len(weapons) for name, weapons in allowlist.items()},
        "skipped": sorted(skipped, key=lambda item: item["file"]),
    }
    top_files = sorted(
        ((name, len(clsids - ignored_non_weapon)) for name, clsids in unresolved.by_file.items()
         if clsids - ignored_non_weapon),
        key=lambda item: (-item[1], item[0]))[:5]
    top_text = ", ".join(f"{name} ({count})" for name, count in top_files) or "none"
    skipped_text = (", ".join(item["file"] for item in report["skipped"]) or "none")
    if weapon_reference_count > 0:
        logging.getLogger(__name__).warning(
            "Anticheat: allowed-weapons generation left %d CLSID reference(s) unresolved "
            "for %s; top files: %s; skipped files: %s; runtime resolved %d; "
            "%d known non-weapon reference(s) ignored",
            weapon_reference_count, dcs_path, top_text, skipped_text,
            len(runtime_resolved_clsids), non_weapon_reference_count)
    elif non_weapon_reference_count > 0:
        logging.getLogger(__name__).info(
            "Anticheat: allowed-weapons generation left no weapon CLSID reference unresolved "
            "for %s; %d known non-weapon reference(s) ignored; skipped files: %s; "
            "runtime resolved %d",
            dcs_path, non_weapon_reference_count, skipped_text,
            len(runtime_resolved_clsids))
    return allowlist, report


def build_allowlist(dcs_path: str, extra_roots: list[str | Path] | None = None,
                    *, runtime_map: dict[str, str] | None = None,
                    non_weapon_clsids: set[str] | None = None,
                    station_map: dict[str, list[str]] | None = None
                    ) -> tuple[dict[str, list[str]], dict]:
    """Execute the DCS and extra-root luas and return (allowlist, report).

    Extra roots are scanned after the DCS install root; a later root replaces an earlier
    root's entry for the same aircraft typeName. Stock MissionEditor payload presets fill
    aircraft types without module-derived weapons. *runtime_map* resolves CLSIDs left
    unresolved by the offline data (DCS runtime API results). *non_weapon_clsids* are
    CLSIDs DCS reported without a wsType and are excluded from the warning count only.
    *station_map* is the DCS unit-database per-aircraft station table (aircraft typeName ->
    allowed CLSIDs) reported by the runtime hook and unioned into every aircraft's allowed set.
    """
    roots = aircraft_roots(dcs_path, extra_roots)
    return _generate(dcs_path, roots, roots, stock_presets=True, runtime_map=runtime_map,
                     non_weapon_clsids=non_weapon_clsids, station_map=station_map)


def build_mod_allowlist(dcs_path: str, mods_root: str | Path,
                        *, runtime_map: dict[str, str] | None = None,
                        non_weapon_clsids: set[str] | None = None
                        ) -> tuple[dict[str, list[str]], dict]:
    """Execute one instance's ``Mods/aircraft`` luas and return its mod-only allowlist.

    The DCS installation's weapon pack and wsTypes database still resolve CLSIDs; aircraft
    entries come from *mods_root* only (no stock MissionEditor presets). *runtime_map*
    resolves CLSIDs left unresolved by the offline data. *non_weapon_clsids* are CLSIDs DCS
    reported without a wsType and are excluded from the warning count only.
    """
    core = Path(dcs_path) / "CoreMods" / "aircraft"
    mods = Path(mods_root)
    loadout_roots = [core, mods] if mods != core else [core]
    return _generate(dcs_path, loadout_roots, [mods], runtime_map=runtime_map,
                     non_weapon_clsids=non_weapon_clsids)


def _source_stats(root: Path, suffixes: tuple[str, ...] = (".lua",)
                  ) -> list[tuple[str, int, int]]:
    """Relative path, size and mtime_ns of every matching file below *root*, deterministically."""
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
                if not entry.name.endswith(suffixes):
                    continue
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            result.append((prefix + entry.name, stat.st_size, stat.st_mtime_ns))

    visit(root, "")
    return result


def _digest_root(digest, root: Path, suffixes: tuple[str, ...] = (".lua",)) -> None:
    digest.update(b"root\0")
    digest.update(str(root).encode("utf-8"))
    digest.update(b"\0")
    files = _source_stats(root, suffixes)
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
    """SHA-256 over every general input: the aircraft roots, each Lua file, the stock
    MissionEditor preset directory, the MissionGenerator pylon data, the weapon
    encyclopedia names and wsTypes.lua."""
    digest = hashlib.sha256()
    for root in aircraft_roots(dcs_path, extra_roots):
        _digest_root(digest, root)
    stock = stock_presets_root(dcs_path)
    digest.update(b"stock_presets\0")
    _digest_root(digest, stock)
    digest.update(b"generator_pylons\0")
    _digest_root(digest, generator_data_root(dcs_path))
    digest.update(b"enc_weapon\0")
    _digest_root(digest, enc_weapon_root(dcs_path), (".txt",))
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


def runtime_weapons_path() -> Path:
    """The runtime CLSID -> weapon typeName cache file under the bot cache root."""
    return CACHE_ROOT / RUNTIME_WEAPONS_FILENAME


def _normalize_runtime_map(raw) -> dict[str, str]:
    """CLSID -> weapon typeName mapping with non-string or empty entries dropped."""
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str] = {}
    for clsid, type_name in raw.items():
        if not isinstance(clsid, str) or not clsid.strip():
            continue
        if not isinstance(type_name, str) or not type_name.strip():
            continue
        result[clsid.strip()] = type_name.strip()
    return result


def load_runtime_weapons(fingerprint: str, path: str | Path | None = None) -> dict[str, str]:
    """The CLSID -> typeName map stored for one DCS installation fingerprint."""
    target = Path(path) if path is not None else runtime_weapons_path()
    try:
        if target.stat().st_size > MAX_ALLOWLIST_BYTES:
            return {}
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return _normalize_runtime_map(raw.get(str(fingerprint)))


def merge_runtime_weapons(fingerprint: str, updates: dict[str, str],
                          path: str | Path | None = None) -> int:
    """Merge *updates* into the fingerprint's runtime map atomically.

    Returns the number of new or changed CLSID entries; 0 means the stored map is
    unchanged and no write happens.
    """
    mapping = _normalize_runtime_map(updates)
    if not mapping:
        return 0
    target = Path(path) if path is not None else runtime_weapons_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    existing = _normalize_runtime_map(raw.get(str(fingerprint)))
    changed = sum(1 for clsid, type_name in mapping.items()
                  if existing.get(clsid) != type_name)
    if not changed:
        return 0
    existing.update(mapping)
    raw[str(fingerprint)] = existing
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(raw, indent=1, sort_keys=True) + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=".dcs_clsid_weapons.", suffix=".tmp",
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
    return changed


def aircraft_stations_path() -> Path:
    """The runtime per-aircraft station CLSID map cache file under the bot cache root."""
    return CACHE_ROOT / AIRCRAFT_STATIONS_FILENAME


def _normalize_station_map(raw) -> dict[str, list[str]]:
    """Aircraft typeName -> sorted unique station CLSIDs; malformed entries dropped."""
    if not isinstance(raw, dict):
        return {}
    result: dict[str, list[str]] = {}
    for aircraft, clsids in raw.items():
        if not isinstance(aircraft, str) or not aircraft.strip():
            continue
        if not isinstance(clsids, (list, tuple, set, frozenset)):
            continue
        cleaned = sorted({clsid.strip() for clsid in clsids
                          if isinstance(clsid, str) and clsid.strip()})
        if cleaned:
            result[aircraft.strip()] = cleaned
    return result


def station_map_digest(station_map) -> str:
    """Stable SHA-256 over a normalized station map (empty string for an empty map)."""
    normalized = _normalize_station_map(station_map)
    if not normalized:
        return ""
    digest = hashlib.sha256()
    for aircraft in sorted(normalized):
        digest.update(b"aircraft\0")
        digest.update(aircraft.encode("utf-8"))
        digest.update(b"\0")
        for clsid in normalized[aircraft]:
            digest.update(b"clsid\0")
            digest.update(clsid.encode("utf-8"))
            digest.update(b"\0")
    return digest.hexdigest()


def load_aircraft_stations(fingerprint: str, path: str | Path | None = None
                           ) -> dict[str, list[str]]:
    """The DCS unit-database station map stored for one DCS installation fingerprint."""
    target = Path(path) if path is not None else aircraft_stations_path()
    try:
        if target.stat().st_size > MAX_ALLOWLIST_BYTES:
            return {}
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return _normalize_station_map(raw.get(str(fingerprint)))


def store_aircraft_stations(fingerprint: str, stations,
                            path: str | Path | None = None) -> int:
    """Replace the fingerprint's station map atomically; returns the changed aircraft count.

    0 means the stored map is unchanged and no write happens.
    """
    mapping = _normalize_station_map(stations)
    if not mapping:
        return 0
    target = Path(path) if path is not None else aircraft_stations_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    existing = _normalize_station_map(raw.get(str(fingerprint)))
    if existing == mapping:
        return 0
    changed = sum(1 for aircraft in set(existing) | set(mapping)
                  if existing.get(aircraft) != mapping.get(aircraft))
    raw[str(fingerprint)] = mapping
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(raw, indent=1, sort_keys=True) + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=".dcs_aircraft_stations.", suffix=".tmp",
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
    return changed


def runtime_nonweapons_path() -> Path:
    """The runtime no-wsType CLSID cache file under the bot cache root."""
    return CACHE_ROOT / RUNTIME_NONWEAPON_FILENAME


def load_non_weapon_clsids(fingerprint: str, path: str | Path | None = None) -> set[str]:
    """The CLSIDs DCS reported without a wsType for one DCS installation fingerprint."""
    target = Path(path) if path is not None else runtime_nonweapons_path()
    try:
        if target.stat().st_size > MAX_ALLOWLIST_BYTES:
            return set()
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(raw, dict):
        return set()
    return set(_normalize_clsid_list(raw.get(str(fingerprint))))


def merge_non_weapon_clsids(fingerprint: str, clsids, path: str | Path | None = None) -> int:
    """Merge *clsids* into the fingerprint's no-wsType set atomically.

    Returns the number of new CLSID entries; 0 means the stored set is unchanged and no
    write happens.
    """
    updates = _normalize_clsid_list(list(clsids) if clsids is not None else None)
    if not updates:
        return 0
    target = Path(path) if path is not None else runtime_nonweapons_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    existing = set(_normalize_clsid_list(raw.get(str(fingerprint))))
    added = [clsid for clsid in updates if clsid not in existing]
    if not added:
        return 0
    existing.update(added)
    raw[str(fingerprint)] = sorted(existing)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(raw, indent=1, sort_keys=True) + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=".dcs_clsid_nonweapons.", suffix=".tmp",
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
    return len(added)


def ws_tuple_values(value) -> tuple[int, int, int, int] | None:
    """The four numeric wsType elements of a DCS wsType table or JSON array."""
    if isinstance(value, dict):
        numbers: list[int] = []
        for index in range(4):
            raw = value.get(str(index + 1), value.get(index + 1))
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return None
            if isinstance(raw, float) and not raw.is_integer():
                return None
            numbers.append(int(raw))
        return numbers[0], numbers[1], numbers[2], numbers[3]
    if isinstance(value, (list, tuple)) and len(value) >= 4:
        numbers = []
        for raw in value[:4]:
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return None
            if isinstance(raw, float) and not raw.is_integer():
                return None
            numbers.append(int(raw))
        return numbers[0], numbers[1], numbers[2], numbers[3]
    return None


def ws_tuple_type_name(ws: object, section_map: dict[tuple[int, int], str]) -> str | None:
    """Map a DCS wsType tuple to the S_EVENT_SHOT typeName via the wsTypes section map."""
    values = ws_tuple_values(ws)
    if values is None:
        return None
    weapon, prefix, _sub, code = values
    if weapon != 4:
        return None
    segment = PREFIX_BY_WS_TYPE.get(prefix)
    if not segment:
        return None
    name = section_map.get((prefix, code))
    if not name:
        return None
    return f"weapons.{segment}.{name}"


def resolve_ws_types(dcs_path: str, clsid_ws) -> dict[str, str]:
    """CLSID -> typeName from a payload mapping CLSIDs to DCS wsType tuples."""
    if not isinstance(clsid_ws, dict):
        return {}
    section_map = _ws_section_map(dcs_path)
    result: dict[str, str] = {}
    for clsid, ws in clsid_ws.items():
        if not isinstance(clsid, str) or not clsid.strip():
            continue
        type_name = ws_tuple_type_name(ws, section_map)
        if type_name:
            result[clsid.strip()] = type_name
    return result


def batch_runtime_clsids(clsids, batch_size: int = RUNTIME_CLSID_BATCH_SIZE,
                         limit: int = RUNTIME_CLSID_LIMIT) -> list[list[str]]:
    """Unique unresolved CLSIDs split into DCS command batches, capped at *limit*."""
    unique = sorted({clsid.strip() for clsid in (clsids or [])
                     if isinstance(clsid, str) and clsid.strip()})
    if limit is not None and limit >= 0:
        unique = unique[:limit]
    size = max(1, int(batch_size))
    return [unique[index:index + size] for index in range(0, len(unique), size)]


def unresolved_clsids(dcs_path: str | None, instance_name: str | None = None, *,
                      skip_resolved: bool = True) -> list[str]:
    """Unresolved CLSIDs from the cached maps of one installation (and instance mod map).

    With *skip_resolved* CLSIDs already answered by the runtime map for the
    installation fingerprint are left out, so DCS is only asked again after a DCS
    update changes the fingerprint.
    """
    if not dcs_path:
        return []
    dcs_path = os.path.expandvars(str(dcs_path))
    found: set[str] = set()
    for path in (general_cache_path(dcs_path),
                 cache_path(instance_name) if instance_name else None):
        if path is None:
            continue
        cached = read_cache(path)
        if cached:
            found.update(cached.get("unresolved", []))
    if not found:
        return []
    if skip_resolved:
        runtime_map = load_runtime_weapons(general_fingerprint(dcs_path))
        found -= set(runtime_map)
        found -= load_non_weapon_clsids(general_fingerprint(dcs_path))
    return sorted(found)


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
    return {
        "fingerprint": fingerprint,
        "aircraft": _normalize_aircraft(aircraft),
        "unresolved": _normalize_clsid_list(raw.get("unresolved")),
        "runtime_clsids": _normalize_clsid_list(raw.get("runtime_clsids")),
        "non_weapon_clsids": _normalize_clsid_list(raw.get("non_weapon_clsids")),
        "station_map_digest": (raw.get("station_map_digest")
                               if isinstance(raw.get("station_map_digest"), str) else ""),
    }


def _normalize_clsid_list(raw) -> list[str]:
    """Sorted unique CLSID strings from a cache list; anything else is dropped."""
    if not isinstance(raw, (list, tuple)):
        return []
    return sorted({item.strip() for item in raw
                   if isinstance(item, str) and item.strip()})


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


def write_cache_atomic(path: str | Path, fingerprint: str, aircraft: dict, *,
                       unresolved: list[str] | None = None,
                       runtime_clsids: list[str] | None = None,
                       non_weapon_clsids: list[str] | None = None,
                       station_map_digest: str | None = None) -> None:
    """Write the cache beside its final name and replace it atomically."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fingerprint": fingerprint,
        "aircraft": {name: sorted(weapons) for name, weapons in sorted(aircraft.items())},
        "unresolved": _normalize_clsid_list(unresolved or []),
        "runtime_clsids": _normalize_clsid_list(runtime_clsids or []),
        "non_weapon_clsids": _normalize_clsid_list(non_weapon_clsids or []),
        "station_map_digest": str(station_map_digest or ""),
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


def _call_generator(generator, *args, runtime_map: dict[str, str] | None = None,
                    non_weapon_clsids: set[str] | None = None,
                    station_map: dict[str, list[str]] | None = None):
    """Call *generator* with the runtime inputs its signature accepts."""
    try:
        parameters = inspect.signature(generator).parameters
    except (TypeError, ValueError):
        parameters = {}
    kwargs = {}
    if "runtime_map" in parameters:
        kwargs["runtime_map"] = runtime_map
    if "non_weapon_clsids" in parameters:
        kwargs["non_weapon_clsids"] = non_weapon_clsids or set()
    if "station_map" in parameters:
        kwargs["station_map"] = station_map or {}
    return generator(*args, **kwargs)


def _report_clsid_lists(report, runtime_map: dict[str, str],
                        non_weapon_clsids: set[str] | None = None
                        ) -> tuple[list[str], list[str], list[str]]:
    """The persistent unresolved list, runtime-resolved and known non-weapon CLSIDs."""
    unresolved = report.get("unresolved") if isinstance(report, dict) else None
    unresolved_list = _normalize_clsid_list(unresolved)
    runtime_list = report.get("runtime_resolved_clsids") if isinstance(report, dict) else None
    if isinstance(runtime_list, (list, tuple)):
        applied = _normalize_clsid_list(runtime_list)
    else:
        applied = sorted(clsid for clsid in unresolved_list if clsid in runtime_map)
    known = non_weapon_clsids or set()
    known_list = report.get("non_weapon_clsids") if isinstance(report, dict) else None
    if isinstance(known_list, (list, tuple)):
        known_applied = _normalize_clsid_list(known_list)
    else:
        known_applied = sorted(clsid for clsid in unresolved_list
                               if clsid in known and clsid not in runtime_map)
    return unresolved_list, applied, known_applied


def _cache_runtime_matches(cached: dict, runtime_map: dict[str, str],
                           non_weapon_clsids: set[str] | None = None,
                           station_digest: str = "") -> bool:
    """True when the cached map already applied every runtime entry for its unresolved CLSIDs."""
    unresolved = cached.get("unresolved", [])
    applied = sorted(clsid for clsid in unresolved if clsid in runtime_map)
    if applied != sorted(cached.get("runtime_clsids", [])):
        return False
    if str(cached.get("station_map_digest", "")) != str(station_digest or ""):
        return False
    known_scope = non_weapon_clsids or set()
    known = sorted(clsid for clsid in unresolved if clsid in known_scope)
    return known == sorted(cached.get("non_weapon_clsids", []))


def _write_generation(path: Path, fingerprint: str, entry: dict, cancelled,
                      logger: logging.Logger, label: str, part: str,
                      *, unresolved: list[str] | None = None,
                      runtime_clsids: list[str] | None = None,
                      non_weapon_clsids: list[str] | None = None,
                      station_map_digest: str | None = None) -> bool:
    """Write *entry* to *path* unless superseded; returns False when the write was skipped."""
    with _cache_write_lock(path):
        if cancelled is not None and cancelled():
            logger.debug("Anticheat: discarding superseded %s allowed-weapons generation "
                         "for %s", part, label)
            return False
        write_cache_atomic(path, fingerprint, entry, unresolved=unresolved,
                           runtime_clsids=runtime_clsids,
                           non_weapon_clsids=non_weapon_clsids,
                           station_map_digest=station_map_digest)
        return True


def _log_empty_matrix(logger: logging.Logger, warned: set[str] | None, name: str,
                      result: dict) -> None:
    """Warn once per server when the merged allowed-weapons matrix has no aircraft."""
    if result:
        return
    _log_source(logger, warned, "empty_matrix", logging.WARNING,
                "Anticheat: allowed-weapons matrix for %s is empty; every weapon stays "
                "unknown", name)


def _resolve_general_map(dcs_path: str, *,
                         shipped: dict[str, frozenset[str]], label: str,
                         logger: logging.Logger, generator=None,
                         cancelled=None) -> dict[str, frozenset[str]]:
    """Resolve the general map for one installation: cache hit or regeneration.

    An empty cache is treated as missing. A generation failure, including a result with
    0 aircraft, keeps the previous cache (even stale) or *shipped* and never raises.
    """
    general_cache = general_cache_path(dcs_path)
    general_cached = read_cache(general_cache)
    if general_cached is not None and not general_cached["aircraft"]:
        logger.warning("Anticheat: general allowed-weapons cache %s is empty; regenerating",
                       general_cache)
        general_cached = None
    general: dict[str, frozenset[str]] | None = None
    started = time.perf_counter()
    fingerprint_started = time.perf_counter()
    fingerprint = general_fingerprint(dcs_path, recompute=general_cached is None)
    fingerprint_s = time.perf_counter() - fingerprint_started
    runtime_map = load_runtime_weapons(fingerprint)
    non_weapon_clsids = load_non_weapon_clsids(fingerprint)
    station_map = load_aircraft_stations(fingerprint)
    station_digest = station_map_digest(station_map)
    cached_unresolved = general_cached.get("unresolved", []) if general_cached else []
    applied_now = sorted(clsid for clsid in cached_unresolved if clsid in runtime_map)
    known_now = sorted(clsid for clsid in cached_unresolved
                       if clsid in non_weapon_clsids and clsid not in runtime_map)
    cache_hit = (general_cached is not None
                 and general_cached["fingerprint"] == fingerprint)
    if cache_hit and str(general_cached.get("station_map_digest", "")) != station_digest:
        logger.info(
            "Anticheat: runtime station table for %s (%s) changed; regenerating general map",
            label, dcs_path)
        cache_hit = False
    if cache_hit and not _cache_runtime_matches(general_cached, runtime_map,
                                                non_weapon_clsids, station_digest):
        logger.info(
            "Anticheat: runtime CLSID map gained %d entries and %d known non-weapons for "
            "%s (%s); regenerating general map",
            len(set(applied_now) - set(general_cached.get("runtime_clsids", []))),
            len(set(known_now) - set(general_cached.get("non_weapon_clsids", []))),
            label, dcs_path)
        cache_hit = False
    if cache_hit:
        general = dict(general_cached["aircraft"])
        logger.info(
            "Anticheat: allowed-weapons general cache hit for %s (%s) "
            "(fingerprint %.1f s): %d aircraft, %d weapons, runtime resolved %d CLSIDs, "
            "%d known non-weapons, %d station aircraft",
            label, dcs_path, fingerprint_s, len(general),
            sum(len(weapons) for weapons in general.values()), len(applied_now),
            len(known_now), len(station_map))
    elif general_cache.exists() and general_cached is None:
        logger.warning("Anticheat: general allowed-weapons cache %s is unreadable; "
                       "regenerating", general_cache)
    if general is None:
        run_general = generator or build_allowlist
        try:
            allowlist, report = _call_generator(run_general, dcs_path,
                                                runtime_map=runtime_map,
                                                non_weapon_clsids=non_weapon_clsids,
                                                station_map=station_map)
            if not allowlist:
                raise RuntimeError("generation returned 0 aircraft")
            unresolved_list, applied, known_applied = _report_clsid_lists(
                report, runtime_map, non_weapon_clsids)
            entry = {aircraft: sorted(weapons) for aircraft, weapons in sorted(allowlist.items())}
            written = _write_generation(general_cache, fingerprint, entry, cancelled,
                                        logger, label, "general",
                                        unresolved=unresolved_list,
                                        runtime_clsids=applied,
                                        non_weapon_clsids=known_applied,
                                        station_map_digest=station_digest)
            general = _normalize_aircraft(entry)
            if written:
                logger.info(
                    "Anticheat: allowed-weapons general regenerated for %s (%s) in %.1f s: "
                    "%d aircraft, %d weapons, runtime resolved %d CLSIDs, %d known non-weapons, "
                    "%d station aircraft",
                    label, dcs_path, time.perf_counter() - started, len(entry),
                    sum(len(weapons) for weapons in entry.values()), len(applied),
                    len(known_applied), len(station_map))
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
      shipped map (general) or an empty map (mod), logs a warning and never raises. A general
      generation that returns 0 aircraft is a failure, and a general cache whose aircraft map
      is empty is treated as missing.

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
    if general_cached is not None and not general_cached["aircraft"]:
        general_cached = None
    mod_cached = read_cache(mod_cache)
    shipped = _load_fallback(fallback, logger)

    if not generate:
        runtime_map = load_runtime_weapons(general_fingerprint(dcs_path))
        if general_cached is not None:
            general = dict(general_cached["aircraft"])
            applied = sorted(clsid for clsid in general_cached.get("runtime_clsids", [])
                             if clsid in runtime_map)
            logger.info(
                "Anticheat: allowed-weapons general cached matrix for %s (%s): "
                "%d aircraft, %d weapons, runtime resolved %d CLSIDs",
                name, dcs_path, len(general),
                sum(len(weapons) for weapons in general.values()), len(applied))
        else:
            general = dict(shipped)
            logger.info(
                "Anticheat: allowed-weapons general cache missing for %s (%s); "
                "using shipped matrix: %d aircraft", name, dcs_path, len(general))
        if mod_cached is not None:
            mod = dict(mod_cached["aircraft"])
            logger.info(
                "Anticheat: allowed-weapons mod map cached matrix for %s (%s): "
                "%d mod aircraft, runtime resolved %d CLSIDs",
                name, instance_home, len(mod),
                len(sorted(clsid for clsid in mod_cached.get("runtime_clsids", [])
                           if clsid in runtime_map)))
        else:
            mod = {}
            logger.info("Anticheat: allowed-weapons mod map cache missing for %s (%s); "
                        "using 0 mod aircraft", name, instance_home)
        merged = dict(general)
        merged.update(mod)
        result = {aircraft: frozenset(weapons) for aircraft, weapons in merged.items()}
        logger.info(
            "Anticheat: allowed-weapons merged for %s in %.1f s: %d aircraft (%d mod), "
            "%d weapons, runtime resolved %d CLSIDs",
            name, time.perf_counter() - started_all, len(result), len(mod),
            sum(len(weapons) for weapons in result.values()), len(runtime_map))
        _log_empty_matrix(logger, warned, name, result)
        return result

    # -- general map: CoreMods/aircraft and Mods/aircraft of one DCS installation ---------
    general = _resolve_general_map(dcs_path, shipped=shipped,
                                   label=name, logger=logger, generator=generator,
                                   cancelled=cancelled)
    runtime_map = load_runtime_weapons(general_fingerprint(dcs_path))
    non_weapon_clsids = load_non_weapon_clsids(general_fingerprint(dcs_path))

    # -- mod map: Mods/aircraft of one instance ------------------------------------------
    mod_fingerprint_started = time.perf_counter()
    mod_fingerprint = compute_mod_fingerprint(mods_root)
    mod_fingerprint_s = time.perf_counter() - mod_fingerprint_started
    mod: dict[str, frozenset[str]] | None = None
    mod_cache_hit = (mod_cached is not None
                     and mod_cached["fingerprint"] == mod_fingerprint)
    if mod_cache_hit and not _cache_runtime_matches(mod_cached, runtime_map,
                                                    non_weapon_clsids):
        logger.info(
            "Anticheat: runtime CLSID map changed for %s (%s); regenerating mod map",
            name, instance_home)
        mod_cache_hit = False
    if mod_cache_hit:
        mod = dict(mod_cached["aircraft"])
        applied = sorted(clsid for clsid in mod_cached.get("unresolved", [])
                         if clsid in runtime_map)
        logger.info(
            "Anticheat: allowed-weapons mod map cache hit for %s (%s) "
            "(fingerprint %.1f s): %d mod aircraft, runtime resolved %d CLSIDs",
            name, instance_home, mod_fingerprint_s, len(mod), len(applied))
    else:
        started = time.perf_counter()
        if mod_cache.exists() and mod_cached is None:
            logger.warning("Anticheat: mod allowed-weapons cache %s is unreadable; "
                           "regenerating", mod_cache)
        try:
            mod_unresolved: list[str] = []
            mod_applied: list[str] = []
            mod_known: list[str] = []
            if _iter_lua([mods_root]):
                run_mod = mod_generator or build_mod_allowlist
                allowlist, mod_report = _call_generator(
                    run_mod, dcs_path, str(mods_root), runtime_map=runtime_map,
                    non_weapon_clsids=non_weapon_clsids)
                entry = {aircraft: sorted(weapons)
                         for aircraft, weapons in sorted(allowlist.items())}
                mod_unresolved, mod_applied, mod_known = _report_clsid_lists(
                    mod_report, runtime_map, non_weapon_clsids)
                empty = False
            else:
                entry = {}
                empty = True
            written = _write_generation(mod_cache, mod_fingerprint, entry, cancelled,
                                        logger, name, "mod", unresolved=mod_unresolved,
                                        runtime_clsids=mod_applied,
                                        non_weapon_clsids=mod_known)
            mod = _normalize_aircraft(entry)
            if written:
                logger.info(
                    "Anticheat: allowed-weapons mod map regenerated for %s (%s) in %.1f s: "
                    "%d mod aircraft%s, runtime resolved %d CLSIDs",
                    name, instance_home, time.perf_counter() - started, len(entry),
                    " (no Mods/aircraft files)" if empty else "", len(mod_applied))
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
        "%d weapons, runtime resolved %d CLSIDs",
        name, time.perf_counter() - started_all, len(result), len(mod),
        sum(len(weapons) for weapons in result.values()), len(runtime_map))
    _log_empty_matrix(logger, warned, name, result)
    return result
