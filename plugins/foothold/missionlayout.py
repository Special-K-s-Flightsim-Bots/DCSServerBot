"""Verify the two official layouts before taking any blocks from the newer one."""

import datetime
import re

from .missionbatch import ROOT, _at, _check, _differences, _parse
from . import missionwaypoints as waypoints

BLOCKS = ("coalitions", "coalition", "triggers", "trig", "trigrules")
_MANAGED_FIELDS = frozenset((*BLOCKS, "theatre", "version", waypoints.ROOT_FIELD))


def managed_layout(doc):
    # Compare mission identity and the blocks we can replace. Other editor settings stay in the local MIZ.
    result = {k: v for k, v in doc.items() if k in _MANAGED_FIELDS}
    if waypoints.ROOT_FIELD in result:
        # Waypoints reference names. An earlier update can append these in a different order.
        result[waypoints.ROOT_FIELD] = {name: definition for name, (_, definition) in waypoints._definitions(doc).items()}
    return result


def check_player(doc, archive):
    date = doc["date"]
    _check(all(type(date[k]) is int and 0 < date[k] <= 9999 for k in ("Year", "Month", "Day")), "Invalid mission date.")
    datetime.date(date["Year"], date["Month"], date["Day"])
    _check(type(doc["start_time"]) in (int, float) and 0 <= doc["start_time"] < 86400, "Invalid mission start time.")
    _check(isinstance(doc["forcedOptions"], dict) and isinstance(doc["weather"]["clouds"], dict), "Invalid weather or options.")
    for level in ("atGround", "at2000", "at8000"):
        layer = doc["weather"]["wind"][level]
        _check(type(layer["speed"]) in (int, float) and layer["speed"] >= 0
               and type(layer["dir"]) in (int, float) and 0 <= layer["dir"] <= 360, "Invalid wind at " + level + ".")
    _check(ROOT + "dictionary" in archive.namelist() and "options" in archive.namelist(), "Missing briefing or options.")
    dictionary = _parse(archive.read(ROOT + "dictionary"), b"dictionary")
    for field in ("descriptionText", "descriptionBlueTask", "descriptionRedTask", "descriptionNeutralsTask", "sortie"):
        ref = doc[field]
        _check(isinstance(ref, str) and (not ref or isinstance(dictionary.get(ref), str)), "Missing briefing text.")
    _parse(archive.read("options"), b"options")


def _layout(doc, zone_refs=None):
    stale_acls = set()
    groups, units, zones, sides = {}, {}, {}, {}
    countries, group_names, unit_names, zone_names = set(), set(), set(), set()

    def coords(item):
        _check(all(type(item[k]) in (int, float) for k in ("x", "y")), "Invalid coordinates.")

    def identity(row, key, names, records):
        uid, name = row[key], row["name"]
        _check(type(uid) is int and uid > 0 and uid not in records
               and isinstance(name, str) and name.strip() and name not in names, "Duplicate or invalid " + key + " or name.")
        coords(row)
        names.add(name)
        return uid

    for side, listing in doc["coalitions"].items():
        for cid in listing.values():
            _check(type(cid) is int and cid not in sides, "Duplicate country membership.")
            sides[cid] = side
    for side, data in doc["coalition"].items():
        for country in data["country"].values():
            cid = country["id"]
            _check(type(cid) is int and cid not in countries and sides.get(cid) == side, "Invalid coalition membership.")
            countries.add(cid)
            for kind in country.keys() - {"name", "id"}:
                _check(kind in {"vehicle", "plane", "helicopter", "static", "ship"}, "Unknown category.")
                for g in country[kind]["group"].values():
                    groups[identity(g, "groupId", group_names, groups)] = (side, cid, kind, g)
                    _check(g["units"], "Empty group.")
                    for u in g["units"].values():
                        units[identity(u, "unitId", unit_names, units)] = side
                        _check(isinstance(u["type"], str) and u["type"] and type(u.get("heading", 0)) in (int, float),
                               "Invalid unit.")
                    for point in g.get("route", {}).get("points", {}).values():
                        coords(point)
    for z in doc["triggers"]["zones"].values():
        zones[identity(z, "zoneId", zone_names, zones)] = z
        _check(type(z["type"]) is int, "Invalid zone type.")
        if z["type"] == 0:
            _check(type(z["radius"]) in (int, float) and z["radius"] > 0, "Invalid zone radius.")
        else:
            _check(z["type"] == 2 and len(z["verticies"]) == 4, "Invalid polygon.")
            for p in z["verticies"].values():
                coords(p)

    targets = {"groupId": groups, "unitId": units, "linkUnit": units, "linkUnitId": units,
               "helipadId": units, "zoneId": zones}

    def links(table, task=None, ship=None, acls_params=False):
        task = table.get("id", task)
        for k, v in table.items():
            if isinstance(v, dict):
                links(v, task, ship, ship is not None and k == "params" and table.get("id") == "ActivateACLS")
            elif acls_params and k == "unitId" and type(v) is int and v > 0 and v not in units:
                stale_acls.add((ship, v))
            elif k in targets and not (k == "groupId" and task == "EPLRS"):
                _check(type(v) is int and v in targets[k], "Missing task reference.")
                if k == "zoneId" and zone_refs is not None:
                    zone_refs.add(v)

    for _, _, kind, g in groups.values():
        links(g.get("route", {}))
        links(g.get("tasks", {}), ship=g["groupId"] if kind == "ship" else None)
        for u in g["units"].values():
            if "linkUnit" in u:
                links({"linkUnit": u["linkUnit"]})
    for trigger in doc["trigrules"].values():
        for key in ("actions", "rules"):
            for action in trigger[key].values():
                for field, records in (("unit", units), ("group", groups), ("zone", zones)):
                    if field == "zone" and key == "rules" and "zone" not in action["predicate"]:
                        continue
                    if field in action:
                        _check(type(action[field]) is int and action[field] in records, "Missing trigger reference.")
    return groups, zones, sides, stale_acls, units, unit_names


def _can_retire(g, side, kind, groups, new, units, names):
    from .missionroster import _plain_group
    # A release removal cannot recycle identities or remove an aircraft slot.
    name = g["name"]
    if kind in ("plane", "helicopter") or not _plain_group(g):
        return False
    if any(u["unitId"] in units or u["name"] in names or u.get("skill") in ("Client", "Player")
           for u in g["units"].values()):
        return False
    if any(row["name"] == name for _, _, _, row in new.values()):
        return False
    if kind != "vehicle" or name.lower() != side + " sam":
        return True
    if (side not in ("red", "blue") or g.get("lateActivation") is not True
            or g.get("hidden") is not True or g["tasks"] or len(g["route"]["points"]) != 1):
        return False
    point = g["route"]["points"][1]
    if type(point["speed"]) not in (int, float) or point["speed"] != 0 or point["task"]["params"]["tasks"]:
        return False
    return any(s == side and kind == "vehicle" and gid in groups and row.get("lateActivation") is True
               and row["name"].lower().startswith(name.lower() + " ")
               and row["units"][1]["type"] == g["units"][1]["type"]
               for gid, (s, _, kind, row) in new.items())


def warehouse_links(raw):
    """Read dynamic template links once per selected release, without parsing all weapon stock."""
    if not re.match(rb'(?:\xef\xbb\xbf)?\s*warehouses\s*=\s*\{', raw):
        raise ValueError
    header, end = b'\n\t\t\t["aircrafts"] = ', b'\n\t\t\t},'
    links = set()

    def collect(aircraft):
        for category in aircraft.values():
            for name, row in category.items():
                group = row.get("linkDynTempl", 0)
                if type(group) is not int or group < 0 or not isinstance(name, str):
                    raise ValueError
                if group:
                    links.add((group, name))

    offset = 0
    while (pos := raw.find(b"linkDynTempl", offset)) >= 0:
        start = raw.rfind(header, offset, pos)
        stop = raw.find(end, pos)
        if start < 0 or stop < 0 or raw.rfind(end, offset, pos) > start:
            # Compact or reformatted releases use the normal literal reader.
            root = _parse(raw, b"warehouses")
            for section in ("airports", "warehouses"):
                for location in root.get(section, {}).values():
                    collect(location.get("aircrafts", {}))
            break
        offset = stop + len(end)
        collect(_parse(b"aircrafts=" + raw[start + len(header):offset - 1], b"aircrafts"))
    return frozenset(links)


def check_warehouse_links(doc, links):
    missing = set(links)
    for side in doc["coalition"].values():
        for country in side["country"].values():
            for kind in ("plane", "helicopter"):
                for group in country.get(kind, {}).get("group", {}).values():
                    for unit in group["units"].values():
                        missing.discard((group["groupId"], unit.get("type")))
                    if not missing:
                        return
    group, aircraft = min(missing)
    raise waypoints.WaypointReviewError(
        "The new warehouses need aircraft {aircraft} in group {group}. Clear the warehouse option and try again.",
        aircraft=aircraft, group=str(group))


def remove_retired_units(raw, retired):
    """Remove only unit attachments. The same number in the airport table is unrelated."""
    header, footer = b'\n\t["warehouses"] =', b'\n\t}, -- end of ["warehouses"]'
    if header not in raw and raw.startswith(b"warehouses = {\n"):
        # Compact preset saves omit bracketed field names and closing comments.
        header = b'\n\twarehouses ='
        footer = b'\n\t},\n\tairports =' if raw.find(b'\n\tairports =') > raw.find(header) else b'\n\t},\n}'
    start, end = raw.find(header), raw.find(footer)
    if 0 <= start < end and start == raw.rfind(header) and end == raw.rfind(footer):
        # Standard DCS saves have tens of MB of airport stock before this table.
        start += len(header)
        end += 3
    else:
        root = _parse(raw, b"warehouses")
        if "warehouses" not in root:
            return None
        _check(isinstance(root["warehouses"], dict), "Invalid unit warehouses.")
        start, end = root["warehouses"].start, root["warehouses"].end
    prefix = b"units="
    units = _parse(prefix + raw[start:end], b"units", root_spans=True)
    offset = start - len(prefix)
    parts, cursor = [], 0
    removed_implicit = False
    for key in units:
        left, right, value, _ = units.fields[key]
        if key in retired:
            parts.append(raw[cursor:offset + left])
            cursor = offset + right
            removed_implicit |= left == value
        elif removed_implicit and left == value:
            # Lua would renumber later list entries. Warehouse keys are fixed unit IDs.
            parts.extend((raw[cursor:offset + left], b"[%d] = " % key))
            cursor = offset + left
    if parts:
        parts.append(raw[cursor:])
        return b"".join(parts)
    return None


def _auto_cap(before, after):
    # Keep the original EPLRS action. Only DCS automatic CAP tasks may be added.
    if len(before) != 1 or len(after) <= 1:
        return False
    initial = before[1]
    if (initial["auto"] is not True or initial["enabled"] is not True or initial["id"] != "WrappedAction"
            or initial["params"]["action"]["id"] != "EPLRS"):
        return False
    retained = 0
    for i in range(1, len(after) + 1):
        task = after[i]
        if (task["auto"] is not True or task["enabled"] is not True
                or type(task["number"]) is not int or task["number"] != i):
            return False
        p = task["params"]
        if task["id"] == "EngageTargets":
            if (len(task) != 6 or task["key"] != "CAP" or len(p) != 2 or type(p["priority"]) is not int
                    or p["targetTypes"] != {1: "Air"}):
                return False
            continue
        if len(task) != 5 or task["id"] != "WrappedAction" or len(p) != 1:
            return False
        action = p["action"]
        if not any(_differences(initial["params"], p, ("params",))):
            retained += 1
        elif (len(action) != 2 or action["id"] != "Option" or type(action["params"]["name"]) is not int
              or action["params"].keys() - {"name", "value", "targetTypes", "noTargetTypes"}):
            return False
    return retained == 1


_F16_DEFAULTS = dict(F16V_Flag=0, F16V_RWR=2, F16V_WarHUD=2, F16V_CPD=1, F16V_ECM=1,
                     F16V_Powerplant=1, F16V_ScabPlates=1, F16V_HelmetFront=1, F16V_CMDS=1, HelmetMountedDevice=1)


def _group(kind, old, new, transferred, waypoint_fields):
    parked = (kind == "plane" and transferred and old.get("task") == "CAP" and len(old["units"]) == 1
              and old["units"][1].get("skill") == "Client" and old["route"]["points"][1].get("type") == "TakeOffParking")
    tasks = ("route", "points", 1, "task", "params", "tasks")
    checked_tasks = False
    relocated = False
    for p in _differences(old, new):
        left, right = _at(old, p[:-1]).get(p[-1]), _at(new, p[:-1]).get(p[-1])
        valid = False
        if parked and p[:len(tasks)] == tasks and len(p) > len(tasks):
            if not checked_tasks:
                _check(_auto_cap(_at(old, tasks), _at(new, tasks)), "Changed client tasks.")
                checked_tasks = True
            continue
        match kind, p:
            case "vehicle", ("units", int()) if left is None and isinstance(right, dict):
                # Full identity and content checks follow in compare().
                valid = True
            case "vehicle", ("route", "points", int(index), str(name)) if waypoints.property_change(name, left, right):
                waypoint_fields.setdefault(index, []).append((name, left, right))
                valid = True
            case "plane", (("units", 1, "alt") | ("route", "points", 1, "alt")):
                valid = (parked and type(left) in (int, float) and left == 0 and type(right) in (int, float)
                         and type(new["units"][1]["alt"]) is type(new["route"]["points"][1]["alt"])
                         and new["units"][1]["alt"] == new["route"]["points"][1]["alt"])
            case "plane", ("units", 1, "hardpoint_racks"):
                valid = parked and left is True and right is None
            case "vehicle" | "ship" | "static", (("x" | "y",) | ("units", int(), "x" | "y" | "heading")
                                                | ("route", "points", int(), "x" | "y" | "alt")):
                relocated = valid = type(left) in (int, float) and type(right) in (int, float)
            case "ship" | "static", ("route", "points", int(), str(name)):
                relocated = valid = name not in ("command", "script") and waypoints.property_change(name, left, right)
            case "vehicle" | "ship" | "static", ("route", "points", int()) if left is None or right is None:
                from .missionroster import _plain_group
                point = right if left is None else left
                relocated = valid = (isinstance(point, dict) and _plain_group(point)
                                     and ("task" not in point or point["task"]["id"] == "ComboTask"
                                          and not point["task"]["params"]["tasks"]))
            case "vehicle", ("units", int(), "type"):
                valid = (left, right) in (("CHAP_MATV", "CHAP_Atlet"), ("55G6 EWR", "1L13 EWR"))
            case "vehicle", ("units", int(), "AddPropVehicle"):
                valid = left is None and isinstance(right, dict) and all(type(v) is bool for v in right.values())
            case "vehicle", ("route", "points", int(), "task", "params", "tasks", int(), "params",
                             "action", "params", "channel"):
                valid = type(left) is type(right) is int and _at(old, p[:9])["id"] == "ActivateGCI"
            case "plane" | "helicopter" | "vehicle", ("units", int(), "livery_id"):
                valid = right is None or isinstance(right, str)
            case "static", ("units", int(), "tasks"):
                valid = left is None and right == {}
            case "plane" | "helicopter", ("units", int(), "callsign"):
                valid = isinstance(right, dict) or type(right) is int
            case "plane" | "helicopter", ("units", int(i), "callsign", _):
                original = old["units"][i]["callsign"]
                updated = new["units"][i]["callsign"]
                numeric = {int(k) if k in ("1", "2", "3") else k: v for k, v in original.items()}
                valid = len(numeric) == len(original) and waypoints.same(numeric, updated)
            case "plane" | "helicopter", ("units", int(i), "AddPropAircraft", prop):
                valid = (prop == "PilotGender" and type(right) is int or
                         prop in ("AllowJHMCS", "AirRefuelingProbeAdapter") and type(right) is bool or
                         left is None and old["units"][i]["type"] == "F-16C_50" and type(right) is int
                         and right == _F16_DEFAULTS.get(prop))
        _check(valid, "Unsupported change to existing group.")
    return relocated


def compare(a, b, change, *, script_changes=False, retired_units=None):
    groups, zones, sides, stale, old_units, _ = _layout(a)
    new, incoming, owners, unresolved, units, names = _layout(b)
    _check(stale == unresolved, "Changed unresolved carrier reference.")
    layout = change["layout"]
    moved = planes = vehicles = changed = 0
    relocated = False
    waypoint_changes = []
    _check(a["triggers"].keys() == b["triggers"].keys() == {"zones"}, "Unknown trigger fields.")
    for side in a["coalition"].keys() | b["coalition"].keys():
        left, right = a["coalition"][side], b["coalition"][side]
        for k in (left.keys() | right.keys()) - {"country"}:
            _check(not any(_differences(left.get(k), right.get(k), (k,))), "Changed coalition settings.")
    _check(all(owners.get(cid, side) == side for cid, side in sides.items()), "Country changed sides.")
    for gid, (side, cid, kind, g) in groups.items():
        if gid not in new:
            _check(_can_retire(g, side, kind, groups, new, units, names), "Conflicting group removal.")
            if retired_units is not None:
                retired_units.update(u["unitId"] for u in g["units"].values())
            relocated = True
            continue
        other, owner, category, row = new[gid]
        _check((side, kind, g["name"]) == (other, category, row["name"]), "Group identity changed.")
        moved += owner != cid
        fields = {}
        relocated |= _group(kind, g, row, owner != cid, fields)
        for index, values in fields.items():
            point = g["route"]["points"][index]
            if any(name in waypoints.FORMATION_FIELDS for name, _, _ in values):
                for name in waypoints.FORMATION_FIELDS:
                    if all(name != field for field, _, _ in values):
                        values.append((name, point.get(name), point.get(name)))
            waypoint_changes.append(waypoints.Waypoint(gid, (side, cid, g["name"]), index, waypoints.position(point),
                                                       len(g["route"]["points"]) == 1, tuple(values),
                                                       waypoints.roster(g), waypoints.position(row["route"]["points"][index])))
        if g["units"].keys() != row["units"].keys():
            from .missionroster import _plain_group
            first, last = len(g["units"]), len(row["units"])
            _check(kind == "vehicle" and last > first and g["units"].keys() < row["units"].keys()
                   and row["units"].keys() - g["units"].keys() == set(range(first + 1, last + 1)),
                   "Unit roster changed.")
            for i in range(first + 1, last + 1):
                extra = row["units"][i]
                _check(extra["unitId"] not in old_units and extra.get("skill") not in ("Client", "Player")
                       and _plain_group(extra), "Invalid ground unit addition.")
            vehicles += 1
        for i, unit in g["units"].items():
            _check(all(row["units"][i].get(k) == unit.get(k) for k in ("unitId", "name", "skill")),
                   "Unit or slot identity changed.")
    for gid in new.keys() - groups.keys():
        side, _, kind, g = new[gid]
        _check(g.get("lateActivation") is True
               and all(u.get("skill") not in ("Client", "Player") for u in g["units"].values()), "Unexpected active addition.")
        if kind == "vehicle":
            _check(side in ("red", "blue") and g["name"].lower().startswith(side + " sam "), "Unsupported ground addition.")
            vehicles += 1
        else:
            _check(kind == "plane" and side == "red" and g["task"] == "CAP" and g["name"].startswith("RED_"),
                   "Unsupported group addition.")
            planes += 1
    for zid, z in zones.items():
        if zid not in incoming:
            _check(all(other["name"] != z["name"] for other in incoming.values()), "Reassigned zone identity.")
            changed += 1
            continue
        diff = list(_differences(z, incoming[zid]))
        if diff:
            _check(z["type"] == 0 and all(p in (("x",), ("y",), ("radius",)) for p in diff), "Changed zone identity or shape.")
            changed += 1
    for zid in incoming.keys() - zones.keys():
        _check(incoming[zid]["type"] == 0, "Unsupported new polygon.")
        changed += 1
    formations = waypoints.formation_changes(a, b, new, waypoint_changes)
    _check(script_changes or moved or relocated or planes or vehicles or changed or waypoint_changes
           or any(not waypoints.same(before, after) for _, before, after in formations)
           or not any(_differences(managed_layout(a), managed_layout(b))), "Expected a verified layout change.")
    _check((moved, planes, vehicles, changed) == (layout["moved"], change["planes"], change["vehicles"], change["zones"]),
           "Publisher layout counts disagree.")
    keys = layout["keys"]
    for field in ("trig", "trigrules"):
        for path in _differences(a[field], b[field]):
            left, right = _at(a[field], path), _at(b[field], path)
            _check(isinstance(left, str) and right == re.sub(r"\bResKey_Action_[0-9]+\b",
                   lambda m: keys.get(m[0], m[0]), left), "Unrelated trigger change.")
    ignored = {*BLOCKS, waypoints.ROOT_FIELD, "failures", "weather", "date", "forcedOptions", "start_time", "map", "currentKey", "maxDictId"}
    for k in (a.keys() | b.keys()) - ignored:
        _check(not any(_differences(a.get(k), b.get(k), (k,))), "Unsupported author change.")
    return waypoint_changes, formations
