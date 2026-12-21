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

from . import configdoc, configimport, filesupdate as files, missions, releases

MANIFEST = "foothold-mission-updates.json"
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
    _check(isinstance(data, dict) and type(data.get("schema")) is int and data["schema"] == 1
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
        key = change.get("moose")
        _check(isinstance(key, str) and (not key or re.fullmatch(r"Moose_\d{4}-\d\d-\d\d\.lua", scripts.get(key, ""))),
               "Invalid MOOSE transition.")
        result[old, label] = Transition(source, target, old_hash, new_hash, change, old, new, label)
    return result


# Literal-only DCS tables. Retain byte spans so user-authored sections, comments
# and number formatting survive. No script, path or expression is executed.
_TOKEN = re.compile(rb'\}|\[(?:"([^"\\\x00-\x1f]*)"|(-?\d{1,15}))\]\s*=\s*'
                    rb'(\{|"[^"\\]*+(?:\\.[^"\\]*+)*+"|[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|true|false)', re.S)
_SPACE = re.compile(rb'(?:\s+|--(?!\[=*\[)[^\r\n]*)*+')


class _Table(dict):
    __slots__ = ("start", "end")


def _parse(raw, root=b"mission"):
    start = re.match(rb'(?:\xef\xbb\xbf)?\s*' + root + rb'\s*=\s*\{', raw)
    _check(start and len(raw) <= 32 * 1024 * 1024, "Invalid mission table.")
    remaining = 1200000

    def table(i, depth):
        nonlocal remaining
        _check(depth <= 72, "Mission nesting is too deep.")
        result = _Table()
        result.start = i - 1
        while True:
            i = _SPACE.match(raw, i).end()
            entry = _TOKEN.match(raw, i)
            remaining -= 1
            _check(entry and remaining >= 0, "Unsupported mission syntax.")
            i = entry.end()
            value = entry[3]
            if value is None:
                result.end = i
                return result, i
            k = entry[1].decode() if entry[1] is not None else int(entry[2])
            _check(k not in result, "Duplicate mission key.")
            if value == b'{':
                value, i = table(i, depth + 1)
            elif value.startswith(b'"'):
                value = value[1:-1].decode()
            elif value in (b'true', b'false'):
                value = value == b'true'
            else:
                _check(len(value) < 64, "Invalid mission number.")
                value = float(value) if b'.' in value or b'e' in value.lower() else int(value)
                _check(math.isfinite(value), "Invalid mission number.")
            result[k] = value
            i = _SPACE.match(raw, i).end()
            if raw[i:i+1] in (b',', b';'):
                i += 1
            else:
                _check(raw[i:i+1] == b'}', "Missing mission field separator.")

    result, end = table(start.end(), 0)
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


_PLAYER = {"start_time", "date", "weather", "forcedOptions", "currentKey", "maxDictId", "map",
           "pictureFileNameN", "pictureFileNameServer", "pictureFileNameR", "pictureFileNameB",
           "descriptionBlueTask", "descriptionRedTask", "descriptionNeutralsTask", "descriptionText", "sortie"}


def _protected(doc, statics):
    # Existing static objects must still match. Extra player statics are
    # retained and participate in collision checks for incoming aircraft.
    result = {k: v for k, v in doc.items() if k not in _PLAYER}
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
        for obj, field in [(g, "groupId"), *((u, "unitId") for u in g["units"].values())]:
            name = obj["name"].casefold()
            _check(name and name not in names and type(obj[field]) is int and obj[field] > 0
                   and obj[field] not in ids, "New aircraft conflicts with an existing name or ID.")
            names.add(name)
            ids.add(obj[field])


def _operations(a, b, change):
    planes, vehicles, zones = set(), set(), set()
    for p in _differences(a, b):
        if p[0] in ("weather", "date", "start_time", "forcedOptions", "maxDictId", "currentKey") or (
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


def _proof(archive, entries, old):
    hashes = {}
    for n, entry in entries.items():
        if n == RESOURCE:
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
    statics: dict
    before: str
    after: str
    additions: dict
    replacements: dict
    blobs: dict
    prior_configs: dict = field(default_factory=dict)

    @property
    def size(self):
        return sum(len(x) for group in (self.blobs, self.additions, self.replacements, self.prior_configs)
                   for x in group.values())


def _read_archive(data, asset, tag, digest, label):
    _check(len(data) == asset.size and files.digest(data) == asset.digest, "Published release ZIP changed.")
    _, miz = missions.mission_from_release_zip(data, tag, max_bytes=files.MAX_MISSION_BYTES)
    _check(files.digest(miz) == digest, "Published mission checksum mismatch.")
    info = missions._parse_mission_bytes(miz)
    _check(info.map == label and info.mission_version == tag, "Wrong map or mission version.")
    return zipfile.ZipFile(io.BytesIO(miz))


def prepare(rule: Transition, source: bytes, target: bytes) -> Plan:
    """Verify both Publisher inputs once for all matching instances in a review."""
    with (_read_archive(source, rule.source, rule.old, rule.old_hash, rule.map) as old,
          _read_archive(target, rule.target, rule.new, rule.new_hash, rule.map) as new):
        left, right = _members(old), _members(new)
        change = rule.change
        scripts, key = change["scripts"], change["moose"]
        previous = scripts.get(key, "")
        incoming = {**scripts, key: MOOSE} if key else scripts
        refs = _parse(old.read(RESOURCE), b"mapResource")
        updated = _parse(new.read(RESOURCE), b"mapResource")
        _bindings(refs, scripts)
        _bindings(updated, incoming)
        _check(updated == ({**refs, key: MOOSE} if key else refs), "Unrelated resource change.")
        hashes = _proof(old, left, previous)
        target_hashes = _proof(new, right, previous)
        expected = hashes.copy()
        blobs = {}
        prior_configs = {}
        for k, filename in incoming.items():
            src, dst = ROOT + scripts[k], ROOT + filename
            prior = expected.pop(src)
            if dst != src:
                _check(dst not in expected, "MOOSE filename is already in use.")
            expected[dst] = target_hashes[dst]
            if dst != src or prior != expected[dst]:
                blobs[dst] = zlib.compress(new.read(dst), 1)
                if filename in missions.CONFIG_FILES.values():
                    prior_configs[dst] = zlib.compress(old.read(src), 1)
        _check(expected == target_hashes, "Unexpected archive member change.")
        raw = new.read("mission")
        a, b = _parse(old.read("mission")), _parse(raw)
        planes, changed = _operations(a, b, change)
        statics = {(s, i): tuple(c["static"]["group"]) for s, side in a["coalition"].items()
                   for i, c in side["country"].items() if "static" in c}

        def spans(paths):
            return {p: raw[v.start:v.end] for p in paths for v in [_at(b, p)]}

        _identities(a, [_at(b, p) for p in planes])
        return Plan(rule, refs, hashes, statics, _protected(a, statics), _protected(b, statics),
                    spans(planes), spans(changed), blobs, prior_configs)


def _patch(raw, doc, plan):
    edits = []
    for path, block in plan.replacements.items():
        local = _at(doc, path)
        edits.append((local.start, local.end, block))
    additions = {}
    for path, block in plan.additions.items():
        parent = _at(doc, path[:-1])
        _check(path[-1] not in parent, "Aircraft slot already taken.")
        additions.setdefault(parent.end - 1, []).append(b'\n[%d] = ' % path[-1] + block + b',\n')
    for offset, parts in additions.items():
        edits.append((offset, offset, b''.join(parts)))
    chunks, start = [], 0
    for i, j, block in sorted(edits):
        _check(start <= i, "Overlapping edits.")
        chunks.extend((raw[start:i], block))
        start = j
    result = b''.join([*chunks, raw[start:]])
    _check(_protected(_parse(result), plan.statics) == plan.after, "Updated mission did not match the target.")
    return result


def build_copy(plan: Plan, data: bytes, *, review=False) -> bytes | None:
    _check(0 < len(data) <= files.MAX_MISSION_BYTES, "Invalid source size.")
    change = plan.rule.change
    key = change["moose"]
    previous = change["scripts"].get(key, "")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = _members(archive)
        hashes = _proof(archive, entries, previous)
        # Extra player cartridges are opaque. Publisher-owned files still have to match.
        for name in hashes.keys() - plan.hashes.keys():
            if ((name.lower() == "dtc/" and entries[name].file_size == 0)
                    or re.fullmatch(r"DTC/[^/\\:\x00-\x1f]+\.dtc", name, re.IGNORECASE | re.ASCII)):
                del hashes[name]
        _check(hashes == plan.hashes, "Modified or missing script or mission resource.")
        mapping = archive.read(RESOURCE)
        refs = _parse(mapping, b"mapResource")
        _bindings(refs, change["scripts"])
        _check(all(refs.get(k) == v for k, v in plan.resources.items())
               and all(_image(v) for k, v in refs.items() if k not in plan.resources), "Changed mission resources.")
        replacements = {}
        if key:
            _check(mapping.count(previous.encode()) == 1 and not any(
                n.casefold() == (ROOT + MOOSE).casefold() for n in entries), "MOOSE filename conflict.")
            mapped = mapping.replace(previous.encode(), MOOSE.encode())
            _check(_parse(mapped, b"mapResource") == {**refs, key: MOOSE}, "MOOSE binding mismatch.")
            replacements[RESOURCE] = mapped
            # Keep the original ZIP attributes, including its timestamp, across copies.
            renamed = copy(entries.pop(ROOT + previous))
            renamed.filename = renamed.orig_filename = ROOT + MOOSE
            entries[renamed.filename] = renamed
        raw = archive.read("mission")
        doc = _parse(raw)
        _check(_protected(doc, plan.statics) == plan.before, "Local groups, triggers or zones differ from the source.")
        _identities(doc, [_parse(b"mission=" + group) for group in plan.additions.values()])
        if plan.additions or plan.replacements:
            replacements["mission"] = _patch(raw, doc, plan)
        if review:
            return None
        replacements.update({k: zlib.decompress(v) for k, v in plan.blobs.items()})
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
    source_hash: str = ""
    written: str = ""
    source_path: str = field(default="", init=False)

    @property
    def config(self):
        return missions.ConfigTarget(missions.config_variant(self.info.config_entry, self.info.map))


async def inventory(server, rules, tag, first):
    items = []
    installed = await missions._list_missions(server, for_update=True)
    for info in installed:
        rule = rules.get((info.release, info.map))
        item = Item(first + len(items), info, rule)
        items.append(item)
        if info.release == tag:
            item.message = "Already on this release."
        elif not rule or info.mission_version != info.release:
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


async def download_plan(rule: Transition) -> Plan:
    source = await releases.download(rule.source, max_bytes=files.MAX_MISSION_BYTES)
    target = await releases.download(rule.target, max_bytes=files.MAX_MISSION_BYTES)
    return await asyncio.to_thread(prepare, rule, source, target)


async def review(server, item, plans):
    path, dest = await _location(server, item)
    await _check_destination(server, dest)
    rule = item.rule
    if rule.source not in plans:
        plan = await download_plan(rule)
        _check(sum(p.size for p in plans.values()) + plan.size <= MAX_PLANS, "Select fewer maps for this review.")
        plans[rule.source] = plan
    plan = plans[rule.source]
    _check(plan.rule == rule, "Ambiguous transition.")
    source = await missions.update_source(server, path)
    data = await server.node.read_file(source)
    await asyncio.to_thread(build_copy, plan, data, review=True)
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
    output = await asyncio.to_thread(build_copy, plans[item.rule.source], data)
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
    return await missions.write_updated_config(server, target, current, update.text, make_backup=False, remember=True)


@dataclass
class Batch:
    release: releases.Release
    groups: list[Group]
    plans: dict = field(default_factory=dict)
    queue: list = field(default_factory=list)
    phase: str = "select"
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
            group.rows = rows
            groups.append(group)
        self.groups = groups
        self.start("checking")

    def start(self, phase):
        self.phase = phase
        self.queue = [(g, r) for g in self.groups for r in g.ready]
        self.count = len(self.queue)
        _check(self.count, "No verified missions to copy.")
