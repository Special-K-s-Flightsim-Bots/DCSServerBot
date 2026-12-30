"""Optional warehouse transfer for a full Foothold download."""

import asyncio
import io
import zipfile
import zlib
from dataclasses import dataclass, replace

from . import filesupdate as files, missions
from .missionbatch import _parse


@dataclass(frozen=True)
class _Layout:
    map: str
    variant: str
    theatre: str
    airports: frozenset[int]
    units: dict
    groups: dict
    aircraft: frozenset[tuple[int, str]]
    links: frozenset[tuple[int, str]]

    def accepts(self, source):
        return (self.map == source.map and self.variant == source.variant and self.theatre == source.theatre
                and self.airports == source.airports and self.units == source.units
                and source.links <= source.aircraft and source.links <= self.aircraft
                and all(self.groups.get(key) == source.groups[key] for key, _ in source.links))


def _inspect(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files._members(archive)
        info = missions.parse_mission_bytes(data)
        if not info or not info.map:
            raise ValueError
        links = set()
        stock = _parse(archive.read("warehouses"), b"warehouses", warehouse_groups=links)
        airports, wanted = stock["airports"], stock["warehouses"]
        if (not isinstance(airports, dict) or not isinstance(wanted, dict)
                or not (airports or wanted) or any(type(k) is not int or k < 0 for k in (*airports, *wanted))):
            raise ValueError
        doc = _parse(archive.read("mission"))
    units, groups, aircraft = {}, {}, set()
    for side, coalition in doc["coalition"].items():
        for country in coalition.get("country", {}).values():
            for kind, category in country.items():
                if not isinstance(category, dict):
                    continue
                for group in category.get("group", {}).values():
                    gid = group["groupId"]
                    if (type(gid) is not int or gid in groups or not isinstance(side, str)
                            or not isinstance(group["name"], str) or not group["name"]):
                        raise ValueError
                    groups[gid] = (group["name"], side)
                    for unit in group.get("units", {}).values():
                        uid = unit["unitId"]
                        if kind in ("plane", "helicopter") and isinstance(unit.get("type"), str):
                            aircraft.add((gid, unit["type"]))
                        if uid in wanted:
                            if (type(uid) is not int or uid in units
                                    or not all(isinstance(unit[key], str) and unit[key] for key in ("name", "type"))):
                                raise ValueError
                            units[uid] = (unit["name"], unit["type"], side)
    if (units.keys() != wanted.keys() or any(gid not in groups for gid, _ in links)
            or not isinstance(doc["theatre"], str) or not doc["theatre"]):
        raise ValueError
    return _Layout(info.map, missions.config_variant(info.config_entry), doc["theatre"],
                   frozenset(airports), units, groups, frozenset(aircraft), frozenset(links))


async def _layout(data):
    if not data or len(data) > files.MAX_MISSION_BYTES:
        raise ValueError
    digest = files.digest(data)
    key = ("warehouse-layout", digest)
    hit, layout = missions._cache_get(key)
    if not hit:
        layout = await asyncio.to_thread(_inspect, data)
        missions._cache_put(key, layout)
    return layout, digest


SOURCE_ERRORS = (ValueError, KeyError, TypeError, AttributeError, EOFError, OSError, RuntimeError, zipfile.BadZipFile,
                 zlib.error)


async def _source(server, plan, target, item):
    # Resolve only a listed mission on this instance. Recheck the original on every read.
    path = await missions.update_source(server, item.path)
    data = await server.node.read_file(path)
    layout, digest = await _layout(data)
    if not target.accepts(layout):
        raise ValueError
    token = files.digest((plan.revision + "\0" + path + "\0" + digest).encode())
    return token, data


async def choices(server, plan):
    items = await missions._list_missions(server, for_update=True)
    result = []
    if not items:
        return result
    target, _ = await _layout(plan.data)
    for item in items:
        if item.map != target.map or missions.config_variant(item.config_entry) != target.variant:
            continue
        try:
            token, _ = await _source(server, plan, target, item)
        except SOURCE_ERRORS:
            continue
        ref = item.relative_path or item.name
        result.append({"name": ref, "value": token + ":" + ref})
    return result


def _copy(data, source):
    with zipfile.ZipFile(io.BytesIO(source)) as old, zipfile.ZipFile(io.BytesIO(data)) as new:
        return files.write_copy(new, files._members(new), {"warehouses": old.read("warehouses")})


async def apply(server, plan, selection):
    token, _, ref = selection.partition(":")
    items = await missions._list_missions(server, for_update=True)
    item = missions.find_mission(items, ref)
    if not item or ref != (item.relative_path or item.name):
        raise ValueError
    target, _ = await _layout(plan.data)
    current, source = await _source(server, plan, target, item)
    if token != current:
        raise ValueError
    return replace(plan, data=await asyncio.to_thread(_copy, plan.data, source))
