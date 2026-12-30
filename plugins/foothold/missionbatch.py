"""Publisher-approved side-by-side updates. No Lua evaluation or in-place edits."""

from __future__ import annotations

import asyncio
import io
import json
import math
import posixpath
import re
import zipfile
import zlib
from copy import copy
from dataclasses import dataclass, field, replace

from . import configimport, filesupdate as files, missionlinks, missions, releases

MANIFEST = "foothold-mission-updates.json"
LAYOUT_MANIFEST = "foothold-mission-updates-v2.json"
ROOT = "l10n/DEFAULT/"
RESOURCE = ROOT + "mapResource"
MOOSE = "Moose_Foothold.lua"
MAX_MANIFEST = 2 * 1024 * 1024
MAX_PLANS = 96 * 1024 * 1024


def _check(condition, reason):
    if not condition:
        raise ValueError(reason)


@dataclass(frozen=True)
class Transition:
    source: releases.ReleaseAsset
    target: releases.ReleaseAsset
    old_hash: str
    new_hash: str
    change: dict
    old: str
    new: str
    map: str


def _unique(items):
    result = dict(items)
    _check(len(items) == len(result), "Duplicate manifest field.")
    return result


def catalog(raw: bytes, release: releases.Release) -> dict[tuple[str, str], Transition]:
    _check(len(raw) <= MAX_MANIFEST, "Oversized mission update manifest.")
    data = json.loads(raw, object_pairs_hook=_unique)
    schema = 2 if LAYOUT_MANIFEST in release.assets else 1
    _check(isinstance(data, dict) and type(data.get("schema")) is int and data["schema"] == schema
           and data.get("release") == release.tag, "Wrong mission update manifest.")
    rows = data.get("transitions")
    _check(isinstance(rows, list) and 0 < len(rows) <= 512, "Invalid transition list.")

    def archive(item):
        _check(isinstance(item, dict), "Missing release archive.")
        name, tag, size = item.get("name"), item.get("tag"), item.get("size")
        _check(isinstance(name, str) and releases._ASSET.fullmatch(name) and releases._MISSION.fullmatch(name)
               and isinstance(tag, str) and releases._TAG.fullmatch(tag) and len(tag) <= 24
               and type(size) is int and 0 < size <= files.MAX_MISSION_BYTES, "Invalid release archive.")
        return releases.ReleaseAsset(name, f"{releases.RELEASE_URL}/download/{tag}/{name}", size,
                                     files._hash(item.get("sha256"))), files._hash(item.get("miz")), tag

    result = {}
    for row in rows:
        _check(isinstance(row, dict), "Invalid transition.")
        source, old_hash, old = archive(row.get("source"))
        target, new_hash, new = archive(row.get("target"))
        _check(new == release.tag and files._version(old) < files._version(new)
               and release.assets.get(target.name) == target, "Update does not match the published release.")
        label, change = files._text(row.get("map")), row.get("change")
        _check((old, label) not in result and isinstance(change, dict)
               and all(type(change.get(k)) is int and 0 <= change[k] <= 4096 for k in ("planes", "vehicles", "zones")),
               "Invalid or ambiguous update.")
        scripts = change.get("scripts")
        _check(isinstance(scripts, dict) and 0 < len(scripts) <= 256
               and all(re.fullmatch(r"ResKey_Action_[0-9]+", k) and isinstance(v, str)
                       and "/" not in files._path(v) and v.endswith(".lua") for k, v in scripts.items())
               and len({v.casefold() for v in scripts.values()}) == len(scripts)
               and any(v in files._CONFIGS for v in scripts.values()), "Invalid script bindings.")
        if "layout" in change:
            layout = change["layout"]
            _check(schema == 2 and isinstance(layout, dict) and layout.keys() == {"moved", "keys"}
                   and type(layout["moved"]) is int and 0 <= layout["moved"] <= 65536
                   and isinstance(layout["keys"], dict) and layout["keys"].keys() <= scripts.keys()
                   and all(isinstance(v, str) and re.fullmatch(r"ResKey_Action_[0-9]+", v) for v in layout["keys"].values())
                   and len(set(layout["keys"].values())) == len(layout["keys"]), "Invalid layout transition.")
        key = change.get("moose")
        _check(isinstance(key, str) and (not key or re.fullmatch(r"Moose_\d{4}-\d\d-\d\d\.lua", scripts.get(key, ""))),
               "Invalid MOOSE transition.")
        result[old, label] = Transition(source, target, old_hash, new_hash, change, old, new, label)
    return result


# Share only a verified catalog for the lifetime of the cached release snapshot.
_cached_catalog: tuple[releases.Release, dict[tuple[str, str], Transition]] | None = None


async def release_catalog(release: releases.Release) -> dict[tuple[str, str], Transition] | None:
    global _cached_catalog
    if _cached_catalog and _cached_catalog[0] is release:
        return _cached_catalog[1]
    for name in (LAYOUT_MANIFEST, MANIFEST):
        _check(name not in release.unverified_assets, "Unverified mission update catalog.")
        asset = release.assets.get(name)
        if asset:
            rules = catalog(await releases.download(asset, max_bytes=MAX_MANIFEST), release)
            _cached_catalog = release, rules
            return rules
    return None


# Literal-only DCS tables. Retain byte spans so user-authored sections, comments
# and number formatting survive. No script, path or expression is executed.
_KEYWORDS = frozenset(b"and break do else elseif end false for function if in local nil not or repeat return then true until while".split())
_TOKEN = re.compile(rb'\}|(?:(?:\[(?:"([^"\\\x00-\x1f]*)"|(-?\d{1,15}))\]|([A-Za-z_][A-Za-z_0-9]*))\s*=\s*)?'
                    rb'(\{|"[^"\\]*+(?:\\.[^"\\]*+)*+"|[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|true|false)', re.S)
_SPACE = re.compile(rb'(?:\s+|--(?!\[=*\[)[^\r\n]*)*+')


class _Table(dict):
    __slots__ = ("start", "end", "fields")


def _parse(raw, root=b"mission", *, root_spans=False, warehouse_groups=None):
    start = re.match(rb'(?:\xef\xbb\xbf)?\s*' + root + rb'\s*=\s*\{', raw)
    # Full downloads need only the location IDs and dynamic links. A stock Syria
    # warehouse exceeds 45 MB. Discard each location's inventory after validating it.
    inventory = warehouse_groups is not None and root == b"warehouses"
    _check(start and len(raw) <= (files.MAX_MEMBER_BYTES if inventory else 32 * 1024 * 1024), "Invalid mission table.")
    remaining = 3600000 if inventory else 1200000

    def table(i, depth, options=False, parent_key=None):
        nonlocal remaining
        _check(depth <= 72, "Mission nesting is too deep.")
        result = _Table()
        result.start = i - 1
        next_index = 1  # Only implicit Lua list fields advance this index.
        while True:
            i = _SPACE.match(raw, i).end()
            entry = _TOKEN.match(raw, i)
            remaining -= 1
            _check(entry and remaining >= 0, "Unsupported mission syntax.")
            i = entry.end()
            value = entry[4]
            if value is None:
                result.end = i
                return result, i
            if entry[1] is not None:
                k = entry[1].decode()
            elif entry[2] is not None:
                k = int(entry[2])
            elif entry[3] is not None:
                _check(entry[3] not in _KEYWORDS, "Invalid mission field name.")
                k = entry[3].decode()
            else:
                k = next_index
                next_index += 1
            _check(k not in result, "Duplicate mission key.")
            if value == b'{':
                value, i = table(i, depth + 1, k == "AddPropAircraft", k)
            elif value.startswith(b'"'):
                value = value[1:-1].decode()
            elif value in (b'true', b'false'):
                value = value == b'true'
            else:
                _check(len(value) < 64, "Invalid mission number.")
                value = float(value) if b'.' in value or b'e' in value.lower() else int(value)
                _check(math.isfinite(value), "Invalid mission number.")
            if inventory:
                if k == "linkDynTempl":
                    _check(type(value) is int and value >= 0, "Invalid dynamic warehouse link.")
                    if value:
                        # The enclosing aircraft entry names the type required in this group.
                        _check(isinstance(parent_key, str) and parent_key, "Invalid dynamic warehouse link.")
                        warehouse_groups.add((value, parent_key))
                if depth == 1:
                    _check(isinstance(value, dict), "Invalid warehouse location.")
                    value = None
            result[k] = value
            end_value = i
            i = _SPACE.match(raw, i).end()
            if raw[i:i+1] in (b',', b';'):
                i += 1
            else:
                _check(raw[i:i+1] == b'}', "Missing mission field separator.")
            if options or k in _AIRCRAFT_FIELDS:
                # The field span includes its separator. The value span is the literal alone.
                if not hasattr(result, "fields"):
                    result.fields = {}
                result.fields[k] = (entry.start(), i, entry.start(4), end_value)

    result, end = table(start.end(), 0, root_spans)
    end = _SPACE.match(raw, end).end()
    if raw[end:end+1] == b';':
        end = _SPACE.match(raw, end + 1).end()
    _check(end == len(raw), "Unexpected code after mission table.")
    return result


def _at(data, path):
    for key in path:
        data = data[key]
    return data


def _fingerprint(value):
    # Sorting preserves the distinction between string and numeric keys. JSON
    # distinguishes booleans from integer IDs, unlike Python's equality.
    def canonical(v):
        if isinstance(v, dict):
            return [(k, canonical(v[k])) for k in sorted(v, key=lambda x: (type(x).__name__, x))]
        return v

    return files.digest(json.dumps(canonical(value), ensure_ascii=False, separators=(",", ":")).encode())


def _differences(a, b, path=()):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in a.keys() | b.keys():
            if k not in a or k not in b:
                yield path + (k,)
            else:
                yield from _differences(a[k], b[k], path + (k,))
    elif type(a) is not type(b) or a != b:
        yield path


def _protected(doc, statics):
    from . import missionlayout

    # Existing static objects must still match. Extra player statics are
    # retained and participate in collision checks for incoming aircraft.
    result = missionlayout.managed_layout(doc)
    if statics is None:
        return _fingerprint(result)
    result["coalition"] = {}
    for side, data in doc["coalition"].items():
        countries = {}
        result["coalition"][side] = dict(data, country=countries)
        for i, country in data["country"].items():
            copy = countries[i] = country.copy()
            static = copy.pop("static", {})
            keep = statics.get((side, i))
            if keep is not None:
                copy["static"] = dict(static, group={k: static["group"][k] for k in keep})
    return _fingerprint(result)


_AIRCRAFT_FIELDS = {"livery_id": "Custom liveries", "onboard_num": "Onboard numbers",
                    "hardpoint_racks": "Weapon loadouts", "AddPropAircraft": "Aircraft options"}


@dataclass(frozen=True)
class _AircraftSlot:
    ai: bool
    original: dict
    target: dict
    insert: int
    spans: dict
    payload: tuple[int, int] | None
    original_payload: dict | None


def _aircraft_units(doc):
    for side in doc["coalition"].values():
        for country in side["country"].values():
            for kind in ("plane", "helicopter"):
                for group in country.get(kind, {}).get("group", {}).values():
                    for unit in group["units"].values():
                        if type(unit.get("unitId")) is int:
                            yield unit["unitId"], unit


def _aircraft_slots(source, target):
    # Verified group transfers may change paths. Only match the same unit across releases.
    existing = dict(_aircraft_units(source))
    start = target["coalition"].start
    slots = {}
    for uid, unit in _aircraft_units(target):
        if uid not in existing:
            continue
        old = existing[uid]
        before = {k: old[k] for k in _AIRCRAFT_FIELDS if k in old}
        after = {k: unit[k] for k in _AIRCRAFT_FIELDS if k in unit}
        spans = {k: (i - start, j - start) for k, (i, j, _, _) in getattr(unit, "fields", {}).items()}
        if isinstance(after.get("AddPropAircraft"), dict):
            props = after["AddPropAircraft"]
            spans[None] = props.start + 1 - start
            for key, (i, j, _, _) in getattr(props, "fields", {}).items():
                spans["AddPropAircraft", key] = (i - start, j - start)
        payload = unit.get("payload")
        span = None
        if isinstance(payload, dict) and isinstance(old.get("payload"), dict):
            # Neither verified layout path permits an author payload change.
            span = (payload.start - start, payload.end - start)
        slots[uid] = _AircraftSlot(old.get("skill") not in ("Client", "Player"), before, after,
                                   unit.start + 1 - start, spans, span, old.get("payload"))
    return slots


_LOADOUT = {"pylons": "Weapon loadouts", "gun": "Weapon loadouts", "ammo_type": "Weapon loadouts",
            "fuel": "Fuel", "chaff": "Countermeasures", "flare": "Countermeasures"}


def _loadout_changes(original, payload):
    fields = {p[0] for p in _differences(original, payload)}
    _check(fields <= _LOADOUT.keys(), "Unsupported local payload change.")
    for key in fields:
        value = payload.get(key)
        if key == "pylons":
            _check(isinstance(value, dict) and all(
                type(index) is int and index > 0 and isinstance(store, dict)
                and store.keys() <= {"CLSID", "settings"} and isinstance(store.get("CLSID"), str)
                and isinstance(store.get("settings", {}), dict) for index, store in value.items()),
                "Invalid aircraft pylons.")
        elif key == "fuel" and isinstance(value, str):
            _check(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value), "Invalid aircraft fuel.")
        else:
            _check(type(value) in (int, float) and value >= 0, "Invalid aircraft payload value.")
    return {_LOADOUT[key] for key in fields}


# Some aircraft put radio, identity and datalink fields inside AddPropAircraft.
_PROTECTED_OPTION = re.compile(
    r"callsign|frequency|radio|datalink|link16|stn_l16|sadl|tn_idm|tacnet|tacan|ilschannel|"
    r"persistentaircraftkey|iff|ky28|unitid|groupid", re.I)


# Only these individual AddPropAircraft values can be approved in a manual review.
_REVIEW_OPTIONS = {
    "STN_L16": ("Datalink station numbers", r"[A-Za-z0-9]{5}"),
    "TN_IDM_LB": ("Datalink station numbers", r"[0-9]{1,3}"),
    "VoiceCallsignLabel": ("Aircraft callsigns", r"[A-Za-z0-9]{2}"),
    "VoiceCallsignNumber": ("Aircraft callsigns", r"[0-9]{1,3}"),
    "OwnshipCallSign": ("Aircraft callsigns", r"[A-Za-z0-9-]{1,12}"),
    "IFFMode2Code": ("IFF Mode 2", r"auto|[0-7]{4}"),
    **{f"IffMode2Digit{i}": ("IFF Mode 2", None) for i in range(1, 5)},
}


def _aircraft_option(name, value, old, target, *, manual=False):
    option = _REVIEW_OPTIONS.get(name) if manual else None
    _check(isinstance(name, str) and name and (option or not _PROTECTED_OPTION.search(name)),
           "Changed aircraft identity, radio or datalink setting.")
    if option:
        _, pattern = option
        valid = (type(value) is int and 0 <= value <= 7 if pattern is None
                 else isinstance(value, str) and re.fullmatch(pattern, value))
        _check(valid, "Invalid aircraft station number, callsign or IFF setting.")
    _check(value is None or type(value) in (str, bool, int, float), "Invalid aircraft option.")
    if name == "AllowJHMCS":
        _check(old is None and target is None and type(value) is bool, "Invalid AllowJHMCS change.")
    elif old is not None and value is not None:
        _check(type(value) is type(old) or type(value) in (int, float) and type(old) in (int, float),
               "Changed aircraft option type.")
    return option[0] if option else None


def _take_aircraft(doc, slots, raw, expected=None, *, manual=False):
    # Only normalize the disposable comparison tree. Re-read the final copy and
    # compare the preserved literals as well as the rest of the mission.
    edits, categories, flags, count, ai = {}, set(), set(), 0, 0
    for uid, unit in _aircraft_units(doc):
        slot = slots.get(uid)
        if slot is None:
            continue
        baseline = slot.original if expected is None else slot.target
        changed = False

        def take(table, field, key, reference, insert):
            # Handle defaults represented by a missing field, including rack removal.
            i, j = slot.spans.get(key, (insert, insert))
            edit = i, j, field
            value, prior = table.get(field), reference.get(field)
            if (expected is not None and edit not in expected) or (
                    expected is None and type(value) is type(prior) and value == prior):
                return False
            _check(isinstance(field, str), "Invalid aircraft option name.")
            if value is None:
                edits[edit] = b""
            else:
                _, _, left, right = table.fields[field]
                edits[edit] = b'["' + field.encode() + b'"]=' + raw[left:right] + b','
            if prior is None:
                table.pop(field, None)
            else:
                table[field] = prior
            return True

        for setting, label in _AIRCRAFT_FIELDS.items():
            value = unit.get(setting)
            if setting == "AddPropAircraft" and isinstance(value, dict) and isinstance(baseline.get(setting), dict):
                # Apply only locally changed keys. Keep other incoming option defaults.
                original, incoming = slot.original[setting], slot.target[setting]
                for name in value.keys() | baseline[setting].keys():
                    option = value.get(name)
                    if not take(value, name, (setting, name), baseline[setting], slot.spans[None]):
                        continue
                    category = _aircraft_option(name, option, original.get(name), incoming.get(name), manual=manual)
                    if name == "AllowJHMCS":
                        continue
                    if name not in original and name not in incoming and type(option) is bool:
                        flags.add(f"{name} = {json.dumps(option)}")
                    else:
                        categories.add(category or label)
                    changed = True
                continue
            if not take(unit, setting, setting, baseline, slot.insert):
                continue
            if setting == "AddPropAircraft":
                _check(isinstance(value, dict) and setting not in baseline, "Missing or invalid aircraft options.")
                for name, option in value.items():
                    if category := _aircraft_option(name, option, None, None, manual=manual):
                        categories.add(category)
            else:
                kind = bool if setting == "hardpoint_racks" else str
                _check(value is None or type(value) is kind, "Invalid aircraft customization.")
            categories.add(label)
            changed = True

        payload = unit.get("payload")
        if slot.payload and isinstance(payload, dict):
            changes = _loadout_changes(slot.original_payload, payload)
            if changes:
                edits[*slot.payload, "payload"] = raw[payload.start:payload.end]
                unit["payload"] = slot.original_payload
                categories.update(changes)
                changed = True
        if changed:
            count += 1
            ai += slot.ai
    if "Fuel" in categories and "Countermeasures" in categories:
        categories -= {"Fuel", "Countermeasures"}
        categories.add("Fuel and countermeasures")
    labels = [*_AIRCRAFT_FIELDS.values(), "Fuel", "Countermeasures", "Fuel and countermeasures",
              "Datalink station numbers", "Aircraft callsigns", "IFF Mode 2"]
    settings = tuple(k for k in labels if k in categories) + tuple(sorted(flags))
    return edits, settings, count if categories else 0, ai if categories else 0


def _identities(doc, incoming):
    names, groups, units = set(), set(), set()
    for data in doc["coalition"].values():
        for country in data["country"].values():
            for kind in ("plane", "helicopter", "vehicle", "ship", "static"):
                for g in country.get(kind, {}).get("group", {}).values():
                    _check(type(g["groupId"]) is int and g["groupId"] not in groups, "Invalid or duplicate group ID.")
                    groups.add(g["groupId"])
                    names.add(g["name"].casefold())
                    for u in g["units"].values():
                        _check(type(u["unitId"]) is int and u["unitId"] not in units, "Invalid or duplicate unit ID.")
                        units.add(u["unitId"])
                        names.add(u["name"].casefold())
    ids = groups | units
    for g in incoming:
        for obj, id_key in [(g, "groupId"), *((u, "unitId") for u in g["units"].values())]:
            name = obj["name"].casefold()
            _check(name and name not in names and type(obj[id_key]) is int and obj[id_key] > 0
                   and obj[id_key] not in ids, "New aircraft conflicts with an existing name or ID.")
            names.add(name)
            ids.add(obj[id_key])


def _operations(a, b, change):
    planes, vehicles, zones = set(), set(), set()
    for p in _differences(a, b):
        if p[0] in ("failures", "weather", "date", "start_time", "forcedOptions", "maxDictId", "currentKey") or (
                len(p) == 2 and p[0] == "map" and p[1] in ("centerX", "centerY", "zoom")):
            continue
        if p[:3] == ("coalition", "red", "country") and p[5:6] == ("group",):
            if len(p) == 7 and p[4] == "plane" and p[-1] not in _at(a, p[:-1]):
                group = _at(b, p)
                _check(group["task"] == "CAP" and group["lateActivation"] is True and group["name"].startswith("RED_")
                       and group["units"] and all(u["skill"] not in ("Client", "Player") for u in group["units"].values()),
                       "Unexpected aircraft group.")
                planes.add(p)
                continue
            if (len(p) >= 10 and p[4] == "vehicle" and p[7] == "units"
                    and p[9] in ("type", "livery_id", "AddPropVehicle")
                    and _at(a, p[:9])["type"] == "CHAP_MATV" and _at(b, p[:9])["type"] == "CHAP_Atlet"):
                vehicles.add(p[:9])
                continue
        if len(p) == 4 and p[:2] == ("triggers", "zones") and p[-1] in ("x", "y"):
            zone = _at(a, p[:3])
            name = zone["name"]
            parent = name.rsplit("-", 1)[0]
            _check(zone["type"] == 0 and re.fullmatch(r".+-[1-9]\d*", name) and all(
                sum(z["name"] == label for z in a["triggers"]["zones"].values()) == 1 for label in (name, parent))
                and all(type(_at(doc, p)) in (int, float) for doc in (a, b)), "Unexpected subzone change.")
            zones.add(p[:3])
            continue
        raise ValueError("Unsupported author change. A full mission is required.")
    _check((len(planes), len(vehicles), len(zones)) ==
           (change["planes"], change["vehicles"], change["zones"]), "Publisher operation counts disagree.")
    return sorted(planes), sorted(vehicles | zones)


def _members(archive):
    entries = files._members(archive)
    for name in entries:
        files._path(name.removesuffix("/"))
    return entries


def _bindings(resources, scripts):
    for key, name in scripts.items():
        _check(resources.get(key) == name and sum(v.casefold() == name.casefold() for v in resources.values()) == 1,
               "Changed or ambiguous script binding.")


def _image(name):
    return name.lower().endswith((".png", ".jpg", ".jpeg", ".bmp", ".dds", ".webp"))


def _proof(archive, entries, old, *, replacing=frozenset(), owned=None):
    # Local stock stays outside the release proof. Only removed unit attachments can change.
    hashes = {}
    for n, entry in entries.items():
        if n == RESOURCE or n in replacing or (owned is not None and n == "mission" and not old):
            continue
        if owned is not None:
            if n not in owned and n != "mission":
                continue
            if missionlinks.audio(n):
                hashes[n] = owned[n]
                continue
        data = archive.read(entry)
        if old:
            _check(old.encode().lower() not in data.lower(), "Direct MOOSE filename reference.")
        if n == ROOT + "dictionary":
            hashes[n] = ""  # Briefings are editable. A missing dictionary is a different mission.
        elif n not in ("mission", "options", "warehouses") and not _image(n):
            hashes[n] = files.digest(data)
    return hashes


@dataclass(frozen=True)
class Plan:
    rule: Transition
    resources: dict
    hashes: dict
    statics: dict | None
    before: str
    after: str
    additions: dict
    replacements: dict
    blobs: dict
    prior_configs: dict = field(default_factory=dict)
    last_rule: int = 0
    aircraft_slots: dict = field(default_factory=dict)
    source_mission: bytes = b""
    static_aircraft: int = 0
    waypoint_merge: object | None = None
    waypoint_only: bool = False
    legacy_alias: bool = False
    removed_zones: tuple = ()
    retired_units: frozenset[int] = frozenset()
    managed_scripts: frozenset[str] = frozenset()
    renames: dict = field(default_factory=dict)
    new_scripts: dict = field(default_factory=dict)
    new_rules: tuple = ()
    warehouse_links: frozenset[tuple[int, str]] = frozenset()

    def output_scripts(self, archive):
        # References in discarded local scripts cannot affect the updated mission.
        for name in archive.namelist():
            if name.lower().endswith(".lua") and name not in self.managed_scripts and name not in self.prior_configs:
                yield archive.read(name)
        for name, blob in self.blobs.items():
            if name.lower().endswith(".lua") and name not in self.prior_configs:
                yield zlib.decompress(blob)

    @property
    def size(self):
        waypoint_bytes = sum(len(f.literal) for f in self.waypoint_merge.formations) if self.waypoint_merge else 0
        rule_bytes = sum(len(row or b"") for _, _, row in self.new_rules)
        return rule_bytes + waypoint_bytes + len(self.source_mission) + sum(len(x) for group in (self.blobs, self.additions, self.replacements, self.prior_configs)
                   for x in group.values())


def _legacy_atlantic(tag, label):
    return label == "South Atlantic" and tag in {"v6.7.0", "v6.7.1", "v6.7.2", "v6.7.5", "v6.7.7", "v6.7.8"}


def matches_mission_version(info, rule: Transition) -> bool:
    return info.mission_version == info.release or (
        not info.mission_version and _legacy_atlantic(info.release, info.map) and "layout" in rule.change)


def _read_archive(data, asset, tag, digest, label, *, legacy=False):
    _check(len(data) == asset.size and files.digest(data) == asset.digest, "Published release ZIP changed.")
    _, miz = missions.mission_from_release_zip(data, tag, max_bytes=files.MAX_MISSION_BYTES)
    _check(files.digest(miz) == digest, "Published mission checksum mismatch.")
    info = missions._parse_mission_bytes(miz)
    _check(info.map == label and (info.mission_version == tag or legacy and not info.mission_version
                                  and info.release == tag), "Wrong map or mission version.")
    return zipfile.ZipFile(io.BytesIO(miz))


class _WarehouseError(ValueError):
    pass


def prepare(rule: Transition, source: bytes, target: bytes, *, manual=False, use_release_warehouses=False) -> Plan:
    """Verify both Publisher inputs once for all matching instances in a review."""
    legacy = manual and _legacy_atlantic(rule.old, rule.map) and "layout" in rule.change
    with (_read_archive(source, rule.source, rule.old, rule.old_hash, rule.map, legacy=legacy) as old,
          _read_archive(target, rule.target, rule.new, rule.new_hash, rule.map) as new):
        left, right = _members(old), _members(new)
        change = rule.change
        scripts, key = change["scripts"], change["moose"]
        previous = scripts.get(key, "")
        incoming = {**scripts, key: MOOSE} if key else scripts
        refs = _parse(old.read(RESOURCE), b"mapResource")
        updated = _parse(new.read(RESOURCE), b"mapResource")
        # Older South Atlantic releases carried an unused duplicate setup binding.
        alias = legacy and refs.get("ResKey_Action_62") == refs.get("ResKey_Action_82") == "SA_SETUP.lua"
        if alias:
            del refs["ResKey_Action_62"]
        _bindings(refs, scripts)
        layout = change.get("layout")
        keys = layout["keys"] if layout else {}
        added, new_rules = {}, ()
        if layout and manual:
            incoming, added = missionlinks.release_files(refs, updated, scripts, keys, key)
        elif layout:
            _check(not (keys.keys() & updated.keys()) and not (set(keys.values()) & refs.keys())
                   and all(k in scripts for k, v in refs.items() if v.lower().endswith(".lua")),
                   "Invalid script key replacements.")
        _bindings(updated, {keys.get(k, k): v for k, v in incoming.items()})
        _check(updated == {**{keys.get(k, k): incoming.get(k, v) for k, v in refs.items()}, **added},
               "Unrelated resource change.")
        renames = {k: v for k, v in incoming.items() if v != scripts[k]}
        hashes = _proof(old, left, previous)
        target_hashes = _proof(new, right, previous)
        expected = hashes.copy()
        blobs = {}
        prior_configs = {}
        managed_scripts = set()
        for k, filename in incoming.items():
            src, dst = ROOT + scripts[k], ROOT + filename
            prior = expected.pop(src)
            if dst != src:
                _check(dst not in expected, "MOOSE filename is already in use.")
            expected[dst] = target_hashes[dst]
            if manual and filename not in missions.CONFIG_FILES.values():
                managed_scripts.add(src)
            if src in managed_scripts or dst != src or prior != expected[dst]:
                blobs[dst] = zlib.compress(new.read(dst), 1)
                if filename in missions.CONFIG_FILES.values():
                    prior_configs[dst] = zlib.compress(old.read(src), 1)
        for filename in added.values():
            name = ROOT + filename
            _check(name not in expected, "Script filename conflict.")
            expected[name] = target_hashes[name]
            blobs[name] = zlib.compress(new.read(name), 1)
        _check(expected == target_hashes, "Unexpected archive member change.")
        links = frozenset()
        if use_release_warehouses:
            from .missionlayout import warehouse_links
            try:
                stock = new.read("warehouses")
                links = warehouse_links(stock)
            except (KeyError, ValueError, AttributeError, TypeError) as exc:
                raise _WarehouseError("Cannot use the new warehouses. Clear the warehouse option and try again.") from exc
            blobs["warehouses"] = zlib.compress(stock, 1)
            del stock
        raw = new.read("mission")
        original = old.read("mission")
        a, b = _parse(original), _parse(raw)
        if legacy:
            _check(a["theatre"] == b["theatre"] == "Falklands" and scripts.get("ResKey_Action_82") == "SA_SETUP.lua",
                   "Wrong map or mission version.")
        if alias:
            _check(not re.search(rb"\bResKey_Action_62\b", original), "Changed or ambiguous script binding.")
        waypoint_merge, waypoint_only = None, False
        removed_zones = ()
        retired_units = set()
        if layout:
            from . import missionlayout
            from .missionwaypoints import Formation, WaypointMerge
            script_changes = bool(manual and (keys or added or renames))
            if script_changes:
                required = {keys.get(k, k) for k in keys.keys() | renames.keys()}
                new_rules = missionlinks.release_actions(a, b, raw, added, required)
            waypoints, formations = missionlayout.compare(a, b, change, script_changes=script_changes,
                                                          retired_units=retired_units)
            incoming_ids = {z["zoneId"] for z in b["triggers"]["zones"].values()}
            removed_zones = tuple((z["zoneId"], z["name"]) for z in a["triggers"]["zones"].values()
                                  if z["zoneId"] not in incoming_ids)
            if removed_zones:
                _check(manual, "Zone removals require the manual mission updater.")
            if waypoints or formations:
                _check(manual, "Waypoint changes require the manual mission updater.")
                waypoint_merge = WaypointMerge(tuple(waypoints), tuple(
                    Formation(name, before, after, raw[after.start:after.end]) for name, before, after in formations))
                waypoint_only = not keys and not added and all(w.position == w.target_position for w in waypoints) and (
                    _protected(waypoint_merge.without_formations(a), None) ==
                    _protected(waypoint_merge.normalized(_parse(raw)), None))
            # compare() already verified trig and trigrules differ only by approved keys.
            if manual and keys:
                # The finished manual copy keeps the player's action numbers.
                b["trig"], b["trigrules"] = a["trig"], a["trigrules"]
            planes, changed, statics = [], ([] if waypoint_only else
                [(k,) for k in missionlayout.BLOCKS if k not in ("trig", "trigrules")]), None
        else:
            planes, changed = _operations(a, b, change)
            statics = {(s, i): tuple(c["static"]["group"]) for s, side in a["coalition"].items()
                       for i, c in side["country"].items() if "static" in c}

        def spans(paths):
            return {p: raw[v.start:v.end] for p in paths for v in [_at(b, p)]}

        _identities(a, [_at(b, p) for p in planes])
        roster, static_count = b"", 0
        if manual:
            from .missionroster import static_aircraft
            section = a["coalition"]
            roster = zlib.compress(original, 1)
            static_count = static_aircraft(section)
        protected = waypoint_merge.without_formations if waypoint_merge else lambda doc: doc
        return Plan(rule, refs, hashes, statics, _protected(protected(a), statics), _protected(protected(b), statics),
                    spans(planes), spans(changed), blobs, prior_configs,
                    last_rule=max(a.get("trigrules", {}), default=0), aircraft_slots=_aircraft_slots(a, b),
                    source_mission=roster, static_aircraft=static_count,
                    waypoint_merge=waypoint_merge, waypoint_only=waypoint_only, legacy_alias=alias,
                    removed_zones=removed_zones, retired_units=frozenset(retired_units),
                    managed_scripts=frozenset(managed_scripts),
                    renames=renames, new_scripts=added, new_rules=new_rules, warehouse_links=links)


def _player_bindings(refs, plan, entries, hashes, *, manual=False, slots=None):
    edits = plan.rule.change.get("layout", {}).get("keys", {})
    if not manual:
        _check(not (set(edits.values()) & refs.keys()), "Incoming script key already used locally.")
    bound = set(slots.values()) if slots else set()
    extra = set()
    for k, name in plan.resources.items():
        if slots and k in slots:
            continue
        if not (k.startswith("ResKey_ImageBriefing_") and _image(name)):
            _check(refs.get(k) == name, "Changed mission resource.")
    for k, name in refs.items():
        _check(isinstance(k, str) and isinstance(name, str), "Invalid resource table.")
        if k in bound or plan.resources.get(k) == name:
            continue
        _check(name and not re.search(r'[/\\:\x00-\x1f]', name) and ROOT + name in entries,
               "Missing or ambiguous custom resource.")
        if re.fullmatch(r"ResKey_ImageBriefing_[0-9]+", k) and _image(name):
            continue
        if manual:
            if name.lower().endswith(".lua") and re.fullmatch(r"ResKey_Action_[0-9]+(?:__reference)?", k):
                extra.add(k)
            continue
        _check(k not in plan.resources and re.fullmatch(r"ResKey_Action_[0-9]+", k)
               and name.lower().endswith(".lua") and ROOT + name not in plan.hashes
               and name.casefold() != MOOSE.casefold()
               and sum(v == name for v in refs.values()) == 1, "Conflicting custom script.")
        extra.add(k)
        hashes.pop(ROOT + name)
    return extra


def _base_doc(doc, last, extra, delayed=None):
    # Omit only verified appended rules from comparison. Keep their original text in the copy.
    if not extra:
        return doc
    rules, trig = doc["trigrules"], doc["trig"]
    added = [i for i in rules if type(i) is int and i > last]
    if not added:
        return doc
    _check(sorted(added) == list(range(last + 1, last + 1 + len(added))), "Non-contiguous custom triggers.")
    stripped = dict(trig)
    fields = ("actions", "flag", "conditions", "funcStartup", "func")
    for key in fields:
        if key in trig:
            stripped[key] = dict(trig[key])
    seen = set()
    for i in added:
        r = rules[i]
        _check(r.keys() <= {"predicate", "comment", "rules", "eventlist", "actions", "colorItem"}
               and r["eventlist"] == ""
               and r["actions"].keys() == {1}, "Unsupported custom trigger.")
        action = r["actions"][1]
        key = action["file"]
        if delayed is not None:
            _check(key not in seen, "Duplicate custom script trigger.")
            seen.add(key)
        call = f'a_do_script_file(getValueResourceByKey(\\"{key}\\"));'
        field, condition = "funcStartup", "return(true)"
        if delayed is not None and r["predicate"] == "triggerOnce":
            ruleset = r["rules"]
            timer = ruleset.get(1)
            seconds = timer.get("seconds") if isinstance(timer, dict) else None
            _check(type(seconds) is int and seconds > 0
                   and ruleset == {1: {"predicate": "c_time_after", "seconds": seconds}}, "Unsupported delayed script trigger.")
            field, condition = "func", f"return(c_time_after({seconds}) )"
            call += f" mission.trig.func[{i}]=nil;"
            delayed[key] = seconds
        else:
            _check(r["predicate"] == "triggerStart" and r["rules"] == {}, "Unsupported custom trigger.")
        _check(key in extra and action == {"file": key, "predicate": "a_do_script_file"}
               and stripped["actions"].pop(i, None) == call
               and stripped["flag"].pop(i, None) is True and stripped["conditions"].pop(i, None) == condition
               and stripped.get(field, {}).pop(i, None) == f"if mission.trig.conditions[{i}]() then mission.trig.actions[{i}]() end",
               "Custom script and trigger disagree.")
    return {**doc, "trig": stripped, "trigrules": {k: v for k, v in rules.items() if k not in added}}


def _patch(raw, doc, plan, extra, custom, *, delayed=None, roster=None, target=None, append=None, slots=None):
    edits = []
    for path, block in plan.replacements.items():
        local = _at(doc, path)
        if path == ("coalition",) and custom:
            # Splice per-mission overrides into the verified target, never the shared plan.
            parts, start = [], 0
            view = memoryview(block)
            for (i, j, _), value in sorted(custom.items()):
                _check(start <= i <= j <= len(block), "Overlapping aircraft edits.")
                parts.extend((view[start:i], value))
                start = j
            block = b"".join([*parts, view[start:]])
        if path == ("coalition",) and roster:
            block = roster.apply_layout(block)
        edits.append((local.start, local.end, block))
    highest = 0 if slots else _trigger_edits(raw, doc, plan, edits)
    return _finish_patch(raw, doc, plan, extra, custom, delayed, roster, target, append, edits, highest, slots)


def _trigger_edits(raw, doc, plan, edits):
    keys = plan.rule.change.get("layout", {}).get("keys", {})
    if keys:
        # A player comment may mention an old key. Only rewrite the action records.
        actions = [doc["trig"]["actions"]]
        actions.extend(r["actions"] for i, r in doc["trigrules"].items() if i <= plan.last_rule)
        for part in actions:
            body = re.sub(rb"\bResKey_Action_[0-9]+\b", lambda m: keys.get(m[0].decode(), m[0].decode()).encode(),
                          raw[part.start:part.end])
            edits.append((part.start, part.end, body))
        highest = max(int(v.rsplit("_", 1)[1]) for v in keys.values())
        if doc["maxDictId"] < highest:
            _check(type(doc["maxDictId"]) is int and doc["maxDictId"] >= 0, "Invalid resource counter.")
            edits.append((*doc.fields["maxDictId"][2:], str(highest).encode()))
        return highest
    return 0


def _finish_patch(raw, doc, plan, extra, custom, delayed, roster, target, append, edits, highest, slots):
    additions = {}
    for path, block in plan.additions.items():
        if roster and append:
            offset, index = append[path]
        else:
            parent = _at(doc, path[:-1])
            _check(path[-1] not in parent, "Aircraft slot already taken.")
            offset, index = parent.end - 1, path[-1]
        additions.setdefault(offset, []).append(b'\n[%d] = ' % index + block + b',\n')
    for offset, parts in additions.items():
        edits.append((offset, offset, b''.join(parts)))
    chunks, start = [], 0
    for i, j, block in sorted(edits):
        _check(start <= i, "Overlapping edits.")
        chunks.extend((raw[start:i], block))
        start = j
    result = b''.join([*chunks, raw[start:]])
    finished = _parse(result)
    saved_edits, _, _, _ = _take_aircraft(finished, plan.aircraft_slots, result, custom, manual=delayed is not None)
    _check(saved_edits == custom, "Aircraft settings mismatch.")
    saved_delays = {} if delayed is not None else None
    base = missionlinks.normalized(_base_doc(finished, plan.last_rule, extra, saved_delays), slots)
    _check(saved_delays == delayed, "Custom script timing changed.")
    if roster:
        from .missionroster import Roster
        saved = Roster()
        saved.normalize(base, result, target)
        _check(saved == roster, "Aircraft additions or removals changed.")
    if plan.waypoint_merge:
        base = plan.waypoint_merge.without_formations(base)
    _check(_protected(base, plan.statics) == plan.after,
           "Updated mission did not match the target.")
    if highest:
        _check(finished["maxDictId"] >= highest, "Resource counter mismatch.")
    return result


def build_copy(plan: Plan, data: bytes, *, review=False, replace_embedded=False, keep_aircraft=()) -> bytes | None:
    # Full plans use the Manager's consent checks. An empty record grants no script,
    # roster or custom mission approvals. None selects the older, limited comparison.
    result = _review_or_build(plan, data, review=review, manual=ManualChanges() if plan.source_mission else None,
                              replace_embedded=replace_embedded, keep_aircraft=keep_aircraft)
    return result if isinstance(result, bytes) else None


def _embedded_changes(original: bytes, local: bytes) -> int:
    baseline = configimport.read_config(missions._decode_text(original))
    current = configimport.read_config(missions._decode_text(local))
    _check(all(k in baseline.stamps and k in current.stamps and baseline.stamps[k].value == current.stamps[k].value
               for k in ("release", "mission_version", "map")), "The embedded Config identity differs.")
    before, after = baseline.settings_by_key, current.settings_by_key
    return sum(k not in before or k not in after or before[k].value != after[k].value
               for k in before.keys() | after.keys())


def _restamp_waypoint_config(stock, local, incoming):
    source, target, current = (text.removeprefix(b"\xef\xbb\xbf").split(b"\n", 3)
                               for text in (stock, incoming, local))
    if (len(source) == len(target) == len(current) == 4 and source[3].lstrip(b"\r\n") == target[3].lstrip(b"\r\n")
            and [line.rstrip(b"\r") for line in current[:3]] == [line.rstrip(b"\r") for line in source[:3]]):
        newline = b"\r\n" if current[0].endswith(b"\r") else b"\n"
        carried = newline.join([*(line.rstrip(b"\r") for line in target[:3]), current[3]])
        syntax = missions.validate_text(missions._decode_text(carried))
        _check(syntax.ok, syntax.error or "Invalid mission Config.")
        return carried
    return None


@dataclass
class ManualChanges:
    counts: tuple[int, int] = (0, 0)
    scripts: tuple[str, ...] = ()
    custom: str = ""
    waypoints: int = field(default=0, compare=False)
    changed_rosters: set[str] = field(default_factory=set, compare=False)
    summary_lines: list[dict] = field(default_factory=list, compare=False)
    script_messages: dict[str, dict] = field(default_factory=dict, compare=False)


def _review_or_build(plan: Plan, data: bytes, *, review: bool, manual: ManualChanges | None = None,
                     replace_embedded=False, keep_aircraft=()) -> bytes | tuple[tuple[str, ...], int | None, tuple[str, ...], int, int]:
    _check(0 < len(data) <= files.MAX_MISSION_BYTES, "Invalid source size.")
    change = plan.rule.change
    key = change["moose"]
    previous = change["scripts"].get(key, "")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = _members(archive)
        retired_units = plan.retired_units
        replacing = plan.managed_scripts if manual is not None else frozenset()
        hashes = _proof(archive, entries, previous, replacing=replacing,
                        owned=plan.hashes if manual is not None else None)
        # Extra player cartridges are opaque. Publisher-owned files still have to match.
        for name in hashes.keys() - plan.hashes.keys():
            if ((name.lower() == "dtc/" and entries[name].file_size == 0)
                    or re.fullmatch(r"DTC/[^/\\:\x00-\x1f]+\.dtc", name, re.IGNORECASE | re.ASCII)):
                del hashes[name]
        config_changes = None
        unstamped = False
        local_configs = {}
        for name, original in plan.prior_configs.items():
            if name in hashes and hashes[name] != plan.hashes[name]:
                stock, local = zlib.decompress(original), archive.read(name)
                lines = stock.split(b"\n", 3)
                unstamped = (manual is not None and len(lines) == 4 and lines[3] == local
                             and lines[0].rstrip() == b"-- Foothold release: " + plan.rule.old.encode()
                             and lines[1].rstrip() == b"-- Foothold mission version: " + plan.rule.old.encode()
                             and lines[2].rstrip() == b"-- Foothold map: " + plan.rule.map.encode())
                # Manual layout updates can change only groups or zones. Config preservation
                # depends on the two release Configs, even when no waypoint changed.
                carried = (_restamp_waypoint_config(stock, local, zlib.decompress(plan.blobs[name]))
                           if manual is not None and "layout" in change else None)
                if carried is not None:
                    local_configs[name] = carried
                elif not unstamped:
                    _check(review or replace_embedded, "Confirm replacement of the modified embedded Config.")
                    if review or manual is not None:
                        config_changes = _embedded_changes(stock, local)
                # Only this verified Config is replaced. Compare every other member as usual.
                hashes[name] = plan.hashes[name]
        original_mapping = mapping = archive.read(RESOURCE)
        refs = _parse(mapping, b"mapResource", root_spans=plan.legacy_alias or bool(plan.renames))
        if (plan.legacy_alias and "ResKey_Action_62" in refs and
                (manual is None or (refs["ResKey_Action_62"] == "SA_SETUP.lua" and
                                    sum(v == "SA_SETUP.lua" for v in refs.values()) > 1))):
            _check(refs.pop("ResKey_Action_62") == "SA_SETUP.lua" and not any(
                re.search(rb"\bResKey_Action_62\b", archive.read(name))
                for name in entries if name not in replacing and (name == "mission" or name.lower().endswith(".lua"))),
                "Changed or ambiguous script binding.")
            start, end, _, _ = refs.fields["ResKey_Action_62"]
            mapping = mapping[:start] + mapping[end:]
        _check(all(isinstance(k, str) and isinstance(v, str) for k, v in refs.items()), "Invalid resource table.")
        slots = None
        if manual is not None:
            slots = missionlinks.script_keys(refs, change["scripts"])
        else:
            _bindings(refs, change["scripts"])
        extra = _player_bindings(refs, plan, entries, hashes, manual=manual is not None, slots=slots)
        _check(replacing <= entries.keys() and hashes == {k: v for k, v in plan.hashes.items() if k not in replacing},
               "Modified or missing script or mission resource.")
        replacements = {}
        keys = {} if slots else change.get("layout", {}).get("keys", {})
        if keys:
            for k in extra:
                body = archive.read(ROOT + refs[k])
                for match in re.finditer(rb"\bResKey_Action_[0-9]+\b", body):
                    ref = match[0].decode()
                    _check(ref not in keys, f"{refs[k]} refers to a retiring script key {ref}.")
        mapped = mapping
        for old, new in keys.items():
            mapped = mapped.replace(b'["' + old.encode() + b'"]', b'["' + new.encode() + b'"]')
        if key and not slots:
            _check(mapping.count(previous.encode()) == 1 and not any(
                n.casefold() == (ROOT + MOOSE).casefold() for n in entries), "MOOSE filename conflict.")
            mapped = mapped.replace(previous.encode(), MOOSE.encode())
            # Keep the original ZIP attributes, including its timestamp, across copies.
            renamed = copy(entries.pop(ROOT + previous))
            renamed.filename = renamed.orig_filename = ROOT + MOOSE
            entries[renamed.filename] = renamed
        raw = archive.read("mission")
        doc = _parse(raw, root_spans=bool(keys))
        if manual is not None and extra:
            extra.intersection_update(action.get("file") for row in doc.get("trigrules", {}).values()
                                      for action in row["actions"].values() if action.get("predicate") == "a_do_script_file")
        added = {}
        if slots and (plan.renames or plan.new_scripts):
            # Re-read spans only if deleting the old, unused South Atlantic entry shifted them.
            fields = _parse(mapped, b"mapResource", root_spans=True) if plan.legacy_alias else refs
            expected = dict(refs)
            edits = []
            occupied = {n.casefold() for n in entries}
            for name in (*plan.renames.values(), *plan.new_scripts.values()):
                _check((ROOT + name).casefold() not in occupied, "Script filename conflict.")
            for author, name in plan.renames.items():
                local = slots[author]
                old = refs[local]
                _check(not any(old.encode().lower() in archive.read(ROOT + refs[k]).lower() for k in extra)
                       and (old == previous or old.encode().lower() not in raw.lower()), "Direct script filename reference.")
                edits.append((*fields.fields[local][2:], b'"' + name.encode() + b'"'))
                expected[local] = name
                renamed = copy(entries.pop(ROOT + old))
                renamed.filename = renamed.orig_filename = ROOT + name
                entries[renamed.filename] = renamed
            if plan.new_scripts:
                _check(type(doc["maxDictId"]) is int and doc["maxDictId"] >= 0, "Invalid resource counter.")
                highest = max([doc["maxDictId"], *(int(match[1]) for k in refs
                               if (match := re.search(r"_([0-9]+)(?:__reference)?$", k)))])
                for target, name in plan.new_scripts.items():
                    _check(type(highest) is int and 0 <= highest < 2147483647, "Invalid resource counter.")
                    highest += 1
                    local = added[target] = f"ResKey_Action_{highest}"
                    expected[local] = name
                    edits.append((fields.start+1, fields.start+1, f'\n["{local}"] = "{name}",'.encode()))
            mapped = missionlinks.splice(mapped, edits)
        elif not slots:
            expected = {keys.get(k, k): MOOSE if k == key else v for k, v in refs.items()}
        else:
            expected = refs
        if mapped != original_mapping:
            _check(_parse(mapped, b"mapResource") == expected, "Script binding mismatch.")
            replacements[RESOURCE] = mapped
        for side in ("Server", "B", "R", "N"):
            for link in doc.get("pictureFileName" + side, {}).values():
                _check(isinstance(link, str) and link in refs and _image(refs[link]) and ROOT + refs[link] in entries,
                       "Missing briefing image.")
        if change.get("layout"):
            from . import missionlayout
            missionlayout.check_player(doc, archive)
        delayed = {} if manual is not None else None
        base = missionlinks.normalized(_base_doc(doc, plan.last_rule, extra, delayed), slots)
        waypoint_merge = plan.waypoint_merge
        if waypoint_merge:
            if manual is not None and waypoint_merge.waypoints:
                from .missioncustom import aligned_waypoints
                waypoint_merge = aligned_waypoints(plan, doc)
            waypoint_merge.apply(base if plan.waypoint_only else _parse(raw), None, review=manual if review else None)
            base = waypoint_merge.without_formations(base)
        labels = ()
        if manual is not None:
            _check(all(k in delayed or not k.endswith("__reference") for k in extra), "Unbound custom script.")
            labels = tuple(sorted(f"{refs[k]} — runs once after {delayed[k]} s" if k in delayed else refs[k] for k in extra))
            if review:
                for key, seconds in delayed.items():
                    label = f"{refs[key]} — runs once after {seconds} s"
                    manual.script_messages[label] = dict(msgid="{script} — runs once after {seconds} s",
                                                         params=dict(script=refs[key], seconds=seconds))
        summary = ""
        keep_zones = set()
        if plan.removed_zones:
            for k in extra:
                script = archive.read(ROOT + refs[k])
                keep_zones.update(zid for zid, name in plan.removed_zones if name.encode() in script
                                  or re.search(rb"\b" + str(zid).encode() + rb"\b", script))
        try:
            _check(not keep_zones, "A custom script uses a removed zone.")
            _check(not unstamped, "Missing Config stamps.")
            custom, settings, count, ai = _take_aircraft(doc, plan.aircraft_slots, raw, manual=manual is not None)
            _identities(doc, [_parse(b"mission=" + group) for group in plan.additions.values()])
            roster, target, append = None, None, {}
            counts = (0, 0)
            if manual is not None:
                from .missionroster import Roster, reference_pair, static_aircraft
                if (plan.source_mission and (static_aircraft(doc["coalition"]) != plan.static_aircraft
                                              or _protected(base, plan.statics) != plan.before)):
                    source, target = reference_pair(plan)
                    for path in plan.additions:
                        parent = _at(doc, path[:-1])
                        offset = parent.end - 1
                        index = max(parent, default=0) + 1 + sum(pos == offset for pos, _ in append.values())
                        append[path] = offset, index
                    roster = Roster()
                    roster.normalize(base, raw, source)

                    roster.check(source, target, plan.output_scripts(archive))
                    if roster.routes:
                        settings += ("Dynamic client waypoints and automatic options",)
                counts = roster.counts if roster else (0, 0)
            if manual is None or roster or not plan.source_mission:
                _check(_protected(base, plan.statics) == plan.before,
                       "Local groups, triggers or zones differ from the source.")

        except (ValueError, KeyError):
            if manual is None or not plan.source_mission:
                raise
            from .missioncustom import merge
            retired_units = set()
            replacements["mission"], summary = merge(plan, archive, raw, extra, delayed, unstamped, keep_zones,
                                                       manual.summary_lines if review else None, slots=slots,
                                                       retired_units=retired_units)
            settings, count, ai, counts = (), 0, 0, (0, 0)
        if manual is not None:
            if review:
                manual.counts, manual.scripts, manual.custom = counts, labels, summary
            else:
                _check(manual == ManualChanges(counts, labels, summary), "Confirm aircraft, script and custom changes for this mission.")
        # The auto-updater supplies no consent. Only a new Boolean AllowJHMCS is automatic.
        _check(review or settings == keep_aircraft, "Confirm the new aircraft settings before updating.")
        if not summary and (plan.additions or plan.replacements or keys):
            replacements["mission"] = _patch(raw, doc, plan, extra, custom, delayed=delayed, roster=roster,
                                             target=target, append=append, slots=slots)
        if waypoint_merge:
            mission = replacements.get("mission", raw)
            replacements["mission"] = waypoint_merge.apply(_parse(mission), mission)
        if added:
            replacements["mission"] = missionlinks.insert_scripts(replacements.get("mission", raw), plan, slots, added, _parse)
        if "warehouses" in plan.blobs:
            _check("warehouses" in entries, "Cannot use the new warehouses. Clear the warehouse option and try again.")
            if plan.warehouse_links:
                from .missionlayout import check_warehouse_links
                check_warehouse_links(_parse(replacements.get("mission", raw)), plan.warehouse_links)
        elif retired_units and "warehouses" in entries:
            from .missionlayout import remove_retired_units
            cleaned = remove_retired_units(archive.read("warehouses"), retired_units)
            if cleaned is not None:
                replacements["warehouses"] = cleaned
        if review:
            return (manual.scripts if manual is not None else tuple(sorted(refs[k] for k in extra)),
                    config_changes, settings, count, ai)
        replacements.update({k: zlib.decompress(v) for k, v in plan.blobs.items()})
        replacements.update(local_configs)
        result = files.write_copy(archive, entries, replacements)
        info = missions._parse_mission_bytes(result)
        _check(info and (info.map, info.release, info.mission_version) ==
               (plan.rule.map, plan.rule.new, plan.rule.new), "Updated mission stamp verification failed.")
        return result


def destination(relative, old, new):
    files._path(relative)
    directory, name = posixpath.split(relative)
    _check(name.lower().endswith(".miz") and ".dcssb" not in directory.casefold().split("/"), "Invalid source path.")
    stem = name[:-4]
    pattern = r"(?<![\d.])" + re.escape(old[1:]) + r"(?![\d.])"
    updated, count = re.subn(pattern, new[1:], stem)
    _check(count <= 1, "More than one version in this filename.")
    if not count:
        updated += "_" + new[1:]
    return posixpath.join(directory, missions.download_filename(updated + ".miz"))


@dataclass
class Item:
    index: int
    info: missions.MissionInfo
    rule: Transition | None
    output: str = ""
    message: str = ""
    message_sentence: dict | None = field(default=None, init=False)
    source_hash: str = ""
    written: str = ""
    source_path: str = field(default="", init=False)
    custom_scripts: tuple[str, ...] = field(default=(), init=False)
    manual: ManualChanges = field(default_factory=ManualChanges, init=False)
    keep_roster: bool = field(default=False, init=False)
    keep_scripts: bool = field(default=False, init=False)
    allow_custom: bool = field(default=False, init=False)
    config_changes: int | None = field(default=None, init=False)
    replace_embedded: bool = field(default=False, init=False)
    aircraft_settings: tuple[str, ...] = field(default=(), init=False)
    customized_aircraft: int = field(default=0, init=False)
    customized_ai: int = field(default=0, init=False)
    keep_aircraft: bool = field(default=False, init=False)
    use_release_warehouses: bool = field(default=False, init=False)

    def copy_plan(self, plans):
        # A release plan is shared across instances. Never change it for a single copy.
        plan = plans[self.rule.source]
        _check(plan.rule == self.rule, "Ambiguous transition.")
        if self.use_release_warehouses:
            _check("warehouses" in plan.blobs, "Cannot use the new warehouses. Clear the warehouse option and try again.")
        elif "warehouses" in plan.blobs:
            blobs = {name: data for name, data in plan.blobs.items() if name != "warehouses"}
            return replace(plan, blobs=blobs, warehouse_links=frozenset())
        return plan

    @property
    def config(self):
        return missions.ConfigTarget(missions.config_variant(self.info.config_entry, self.info.map))


def _candidate(data, candidates):
    # A filename can narrow the download only. Review must still prove the Config body and scripts.
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            matches = [r for r in candidates if all(ROOT+s in names for s in r.change["scripts"].values())]
            return matches[0] if len(matches) == 1 else None
    except (OSError, zipfile.BadZipFile):
        return None


async def inventory(server, rules, tag, first):
    items = []
    installed = await missions._list_missions(server, for_update=True)
    for info in installed:
        rule = rules.get((info.release, info.map))
        if not info.release and not info.mission_version:
            candidates = [r for r in rules.values() if re.search(r"(?<![\d.])" + re.escape(r.old[1:]) +
                                                                  r"(?![\d.])", info.name[:-4])]
            if candidates:
                path = await missions.update_source(server, info.path)
                rule = await asyncio.to_thread(_candidate, await server.node.read_file(path), candidates)
        item = Item(first + len(items), info, rule)
        items.append(item)
        if info.release == tag:
            item.message = "Already on this release."
        elif not rule or not matches_mission_version(info, rule):
            item.message = "No verified update for this map and version."
        else:
            try:
                item.output = destination(info.relative_path, rule.old, rule.new)
            except ValueError as exc:
                item.message = str(exc)
    existing = {i.relative_path.casefold() for i in installed}
    for item in items:
        if item.output.casefold() in existing:
            item.message = "Destination already exists."
    return items


async def _location(server, item):
    base = await server.get_missions_dir()
    path = missions._join(base, *item.info.relative_path.split("/"))
    _check(missions._posix(path) == missions._posix(item.info.path), "Mission directory changed.")
    return path, missions._join(base, *item.output.split("/"))


async def _check_destination(server, dest, *, created=False):
    # loadMission(use_orig=True) can restore an old .dcssb sibling over
    # a new primary. Use the uncached node listing, including non-Foothold files.
    directory, name = posixpath.split(missions._posix(dest))
    patterns = [f".dcssb/{name}", f".dcssb/{name}.orig"]
    if not created:
        patterns.append(name)
    _check(not await server.node.list_files(directory, pattern=patterns),
           "Destination or its bot backup already exists.")


async def download_plan(rule: Transition, *, manual=False, use_release_warehouses=False, prefetch_warehouses=False) -> Plan:
    source = await releases.download(rule.source, max_bytes=files.MAX_MISSION_BYTES)
    target = await releases.download(rule.target, max_bytes=files.MAX_MISSION_BYTES)
    try:
        return await asyncio.to_thread(prepare, rule, source, target, manual=manual,
                                       use_release_warehouses=use_release_warehouses or prefetch_warehouses)
    except _WarehouseError:
        if use_release_warehouses:
            raise
        # A later row requested invalid stock. Only that row should fail its review.
        return await asyncio.to_thread(prepare, rule, source, target, manual=manual)


def _cache_plan(plans, plan):
    # Multiple maps often ship identical scripts. Share immutable compressed bytes within this batch only.
    pool = {blob: blob for p in plans.values() for blob in p.blobs.values()}
    shared = {name: pool.setdefault(blob, blob) for name, blob in plan.blobs.items()}
    other_bytes = sum(p.size - sum(map(len, p.blobs.values())) for p in (*plans.values(), plan))
    _check(other_bytes + sum(map(len, pool)) <= MAX_PLANS, "Select fewer maps for this review.")
    plans[plan.rule.source] = replace(plan, blobs=shared)


async def review(server, item, plans, *, use_release_warehouses=False, warehouse_sources=()):
    path, dest = await _location(server, item)
    await _check_destination(server, dest)
    rule = item.rule
    if use_release_warehouses:
        item.use_release_warehouses = True
    if rule.source not in plans:
        # Fetch the two release archives once, even if a later copy wants different stock.
        plan = await download_plan(rule, manual=True, use_release_warehouses=item.use_release_warehouses,
                                   prefetch_warehouses=rule.source in warehouse_sources)
        _cache_plan(plans, plan)
    plan = item.copy_plan(plans)
    source = await missions.update_source(server, path)
    data = await server.node.read_file(source)
    item.manual = ManualChanges()
    item.keep_roster = item.keep_scripts = item.allow_custom = False
    (item.custom_scripts, item.config_changes, item.aircraft_settings,
     item.customized_aircraft, item.customized_ai) = await asyncio.to_thread(
        _review_or_build, plan, data, review=True, manual=item.manual)
    item.source_path = source
    item.source_hash = files.digest(data)


async def verify_written(server, item, *, rotating=False):
    _, dest = await _location(server, item)
    if rotating:
        await _check_destination(server, dest, created=True)
    actual = await server.node.read_file(dest)
    _check(item.written and files.digest(actual) == item.written, "Could not verify the new copy. Check the destination.")


async def _reviewed_source(server, path, item, message):
    source = await missions.update_source(server, path)
    _check(source == item.source_path, message)
    data = await server.node.read_file(source)
    _check(files.digest(data) == item.source_hash, message)
    return data


async def install(server, item, plans):
    path, dest = await _location(server, item)
    data = await _reviewed_source(server, path, item, "Mission changed after review.")
    approved = ManualChanges(item.manual.counts if item.keep_roster else (0, 0),
                             item.manual.scripts if item.keep_scripts else (),
                             item.manual.custom if item.allow_custom else "")
    output = await asyncio.to_thread(_review_or_build, item.copy_plan(plans), data, review=False, manual=approved,
                                     replace_embedded=item.replace_embedded,
                                     keep_aircraft=item.aircraft_settings if item.keep_aircraft else ())
    await _reviewed_source(server, path, item, "Source changed while making the copy.")
    await _check_destination(server, dest)
    status = await missions._write_bytes(server.node, dest, output, overwrite=False, suffix=".miz")
    _check(missions._status_label(status) != "FILE_EXISTS", "Destination already exists.")
    _check(missions._upload_ok(status), "Node refused the write.")
    item.written = files.digest(output)
    await verify_written(server, item)
    info = replace(item.info, path=dest, relative_path=item.output, name=posixpath.basename(item.output),
                   release=item.rule.new, mission_version=item.rule.new, active=False)
    missions.record_upload(server, dest, info)


@dataclass
class ConfigUpdate:
    current: missions.TargetText
    text: str
    status: str = ""
    editor: str = ""

    @property
    def changed(self):
        return not self.current.present or self.text != self.current.text


@dataclass
class Group:
    server: str
    node: str
    instance: str
    autoscan: bool
    rows: list[Item] = field(default_factory=list)
    notice: str = ""
    rotation: dict = field(default_factory=dict)
    launch: Item | None = None
    configs: dict[missions.ConfigTarget, ConfigUpdate] = field(default_factory=dict)
    load_id: str = ""

    @property
    def ready(self):
        return [r for r in self.rows if not r.message]


def prepare_config(entry, plans, current):
    # The publisher's verified replacement scripts are already in memory. Missions
    # sharing a Saves file may have different map stamps, but must agree on defaults.
    defaults = first_body = None
    ww2 = missions.config_variant(entry) == "WW2"
    for plan in plans:
        text = missions._decode_text(zlib.decompress(plan.blobs[entry]))
        doc = configimport.read_config(text)
        _check(doc.stamps.get("release") and doc.stamps["release"].value == plan.rule.new
               and doc.sections and ("Era" in doc) != ww2 and ("AllowedWW2Planes" in doc) == ww2,
               "Invalid mission Config.")
        if len(plans) > 1:
            body = [line for i, line in enumerate(doc.lines) if i != doc.stamp_lines.get("map")]
            if first_body is not None and body != first_body:
                raise ValueError("Selected missions have different defaults for the same Config.")
            first_body = body
        if defaults is None:
            defaults = doc
    previous = configimport.read_config(current.text) if current.present else None
    # A shared Saves Config can be from a different release than the selected MIZ.
    # Use only an unambiguous, verified baseline matching the saved release.
    clean = None
    stamp = previous.stamps.get("release") if previous else None
    if stamp:
        candidates = {p.prior_configs[entry] for p in plans
                      if p.rule.old == stamp.value and entry in p.prior_configs}
        if len(candidates) == 1:
            clean = configimport.read_config(missions._decode_text(zlib.decompress(candidates.pop())))
            if clean.stamps.get("release") is None or clean.stamps["release"].value != stamp.value:
                clean = None
    return ConfigUpdate(current, missions.merged_config(entry, defaults, previous, "", clean=clean))


async def review_configs(server, group, plans):
    by_target = {}
    for row in group.ready:
        by_target.setdefault(row.config, []).append(row)
    for target, rows in by_target.items():
        try:
            current = await missions.read_saves(server, target)
            sources = dict.fromkeys(r.rule.source for r in rows)
            group.configs[target] = await asyncio.to_thread(
                prepare_config, rows[0].info.config_entry, [plans[s] for s in sources], current)
        except Exception as exc:
            for row in rows:
                row.message = str(exc) if isinstance(exc, ValueError) else "Could not review the instance Config."


async def apply_config(server, target, update):
    """Run only after the new copy has passed read-back verification."""
    current = update.current
    if await missions.saves_path(server, target) != current.path:
        return missions.WriteResult(False, current.path, "stale")
    if not update.changed:
        latest = await missions.read_saves(server, target)
        same = latest.revision == current.revision
        return missions.WriteResult(same, current.path, "unchanged" if same else "stale")
    return await missions.write_updated_config(server, target, current, update.text, remember=True)


@dataclass
class Batch:
    release: releases.Release
    groups: list[Group]
    plans: dict = field(default_factory=dict)
    queue: list = field(default_factory=list)
    phase: str = "select"
    warehouse_sources: set = field(default_factory=set, init=False)
    count: int = 0

    @property
    def immediate(self):
        return [g for g in self.groups if g.rotation.get("load") and len(g.ready) == len(g.rows)]

    def select(self, ids, form):
        selected = set(ids)
        _check(selected and selected <= {str(r.index) for g in self.groups for r in g.ready},
               "Choose one or more eligible missions.")
        groups = []
        for i, group in enumerate(self.groups):
            rows = [r for r in group.ready if str(r.index) in selected]
            if not rows:
                continue
            _check(len({r.output.casefold() for r in rows}) == len(rows), "Two copies would have the same filename.")
            prefix = f"{i}."
            flags = {k: "1" for k in ("add_rotation", "autostart", "load") if form.get(prefix + k) == "1"}
            if flags:
                _check("add_rotation" in flags, "Select Add to rotation before choosing load options.")
                group.rotation = {"server": group.server, **flags}
                if "load" in flags or "autostart" in flags:
                    launch = form.get(prefix + "launch")
                    group.launch = next((r for r in rows if str(r.index) == launch), None)
                    _check(group.launch, "Choose a selected copy to load on each server.")
            for row in rows:
                row.use_release_warehouses = form.get(f"warehouses.{row.index}") == "1"
                if row.use_release_warehouses:
                    self.warehouse_sources.add(row.rule.source)
            group.rows = rows
            groups.append(group)
        self.groups = groups
        self.start("checking")

    def start(self, phase, replacements=(), keep_aircraft=(), keep_roster=(), keep_scripts=(), allow_custom=()):
        queue = [(g, r) for g in self.groups for r in g.ready]
        _check(queue, "No verified missions to copy.")
        if phase == "writing":
            required = {str(row.index) for _, row in queue if row.config_changes is not None}
            _check(set(replacements) == required, "Confirm replacement of each modified embedded Config.")
            aircraft = {str(row.index) for _, row in queue if row.aircraft_settings}
            _check(set(keep_aircraft) == aircraft, "Confirm the new aircraft settings for each mission.")
            roster = {str(r.index) for _, r in queue if any(r.manual.counts)}
            scripts = {str(r.index) for _, r in queue if r.manual.scripts}
            custom = {str(r.index) for _, r in queue if r.manual.custom}
            _check(set(allow_custom) == custom, "Confirm each custom mission update.")
            _check(set(keep_roster) == roster, "Confirm the aircraft additions and removals for each mission.")
            _check(set(keep_scripts) == scripts, "Confirm the custom scripts for each mission.")
            for _, row in queue:
                row.allow_custom = str(row.index) in custom
                row.keep_roster = str(row.index) in roster
                row.keep_scripts = str(row.index) in scripts
                row.replace_embedded = str(row.index) in required
                row.keep_aircraft = str(row.index) in aircraft
        self.phase = phase
        self.queue = queue
        self.count = len(queue)
