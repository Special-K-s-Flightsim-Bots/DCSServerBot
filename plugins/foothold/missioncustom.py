"""Manual custom copies. Apply verified release edits to the player's own mission."""
import re
import zlib
from dataclasses import replace

from . import missionlayout, missionlinks, missionwaypoints
from .missionbatch import (_at, _base_doc, _check, _differences, _parse,
                           _aircraft_option, _REVIEW_OPTIONS, _PROTECTED_OPTION)
from .missionroster import _groups, _plain_group


def _same(a, b):
    return next(_differences(a, b), None) is None


def _records(coalition):
    for side, team in coalition.items():
        for country in team["country"].values():
            for kind in ("plane", "helicopter", "vehicle", "ship", "static"):
                for g in _groups(country, kind).values():
                    yield g["groupId"], (side, country["id"], kind), g


def _aligned_templates(stock, local):
    # A previous copy may have assigned fresh IDs to standalone release templates.
    # Match the entire record except its definition IDs, never a name alone.
    by_name = {g["name"]: (loc, g) for loc, g in local.values()}
    aligned = {}
    occupied = local.keys() | {u["unitId"] for _, g in local.values() for u in g["units"].values()}
    highest = max((*stock, *(u["unitId"] for _, g in stock.values() for u in g["units"].values())), default=0)
    for gid, (loc, g) in stock.items():
        found = local.get(gid)
        if found and found[1]["name"] == g["name"] and all(
                found[1]["units"].get(i, {}).get("unitId") == u["unitId"] for i, u in g["units"].items()):
            continue
        where, copy = by_name.get(g["name"], (None, None))
        if (where == loc and loc[2] in ("plane", "vehicle") and g.get("lateActivation") is True
                and all(u.get("skill") not in ("Client", "Player") for u in g["units"].values())):
            changes = list(_differences(g, copy))
            if changes and all((path == ("groupId",) or len(path) == 3 and path[0] == "units"
                                and path[2] == "unitId") and _at(g, path) in occupied
                               and _at(copy, path) > highest for path in changes):
                aligned[gid] = copy
    return aligned


def aligned_waypoints(plan, doc):
    """Only consult the previous release if an expected waypoint identity is missing."""
    merge = plan.waypoint_merge
    groups = missionwaypoints.groups(doc)
    if all((row := groups.get(w.group_id)) and row[2] == w.identity[2] and
           missionwaypoints.roster(row[3]) == w.units for w in merge.waypoints):
        return merge
    source = _parse(zlib.decompress(plan.source_mission))
    aligned = _aligned_templates({i: (loc, g) for i, loc, g in _records(source["coalition"])},
                                 {i: (loc, g) for i, loc, g in _records(doc["coalition"])})
    return replace(merge, waypoints=tuple(
        replace(w, group_id=g["groupId"], units=missionwaypoints.roster(g))
        if (g := aligned.get(w.group_id)) else w for w in merge.waypoints))


def _validate_local(stock, local, plan, archive):
    aligned = _aligned_templates(stock, local)
    # Keep the release index intact for the diff. Only the identity check uses local IDs.
    indexed = stock.copy()
    for gid, copy in aligned.items():
        loc, _ = indexed.pop(gid)
        indexed[copy["groupId"]] = loc, copy
    old_units = {u["unitId"]: (gid, u) for gid, (_, g) in indexed.items() for u in g["units"].values()}
    present = {u["unitId"] for _, g in local.values() for u in g["units"].values()}
    missing = {g["name"].encode() for gid, (_, g) in indexed.items() if gid not in local}
    missing.update(u["name"].encode() for uid, (_, u) in old_units.items() if uid not in present)
    if missing:
        for script in plan.output_scripts(archive):
            for m in re.finditer(rb"""["']([^"'\r\n]+)["']""", script):
                _check(m[1] not in missing, "A script names a removed group or unit.")
    for gid, (loc, g) in local.items():
        origin, old = indexed.get(gid, (loc, {}))
        _check(not old or (origin[0] == loc[0] and origin[2] == loc[2] and old["name"] == g["name"]),
               "Conflicting group identity.")
        if not _same(old, g):
            _check(_plain_group({k: v for k, v in g.items() if not _same(v, old.get(k))}),
                   "Unverified code in a mission group.")
        for u in g["units"].values():
            parent, prior = old_units.get(u["unitId"], (gid, {}))
            _check(parent == gid, "Reused unit identity.")
            if loc[2] not in ("plane", "helicopter") or prior.get("type") != u["type"]:
                continue
            props = prior.get("AddPropAircraft", {})
            for key, value in u.get("AddPropAircraft", {}).items():
                if not _same(value, props.get(key)) and (key in _REVIEW_OPTIONS or _PROTECTED_OPTION.search(key)):
                    _aircraft_option(key, value, props.get(key), None, manual=True)
    return aligned


def _assign_id(text, row, key, assigned, renumbered):
    # Never redirect a reference to a player's object with the original ID.
    old = str(row[key]).encode()
    _check(len(re.findall(rb"\b" + old + rb"\b", text)) == 1, "Incoming ID has additional references.")
    text, n = re.subn(rb'(\["' + key.encode() + rb'"\]\s*=\s*)' + old + rb'\b',
                      lambda m: m[1] + str(assigned).encode(), text)
    _check(n == 1, "Ambiguous incoming ID.")
    renumbered.add(old)
    row[key] = assigned
    return text


def _array(values):
    return b"{" + b"".join(b"\n[%d]=" % i + text + b"," for i, text in enumerate(values, 1)) + b"\n}"


def _ground_units(prior, current, incoming, raw, block):
    """Keep local order and edits. The release comparison only permits appending new units."""
    if _same(prior, incoming):
        return None
    if _same(prior, current):
        return block[incoming.start:incoming.end]
    rows = {u["unitId"]: u for u in current.values()}
    changes = {}
    for i, unit in incoming.items():
        uid = unit["unitId"]
        if i in prior:
            if uid in rows and _same(rows[uid], prior[i]) and not _same(prior[i], unit):
                changes[uid] = unit
        elif uid in rows:
            _check(_same(rows[uid], unit), "Reused unit identity.")
        else:
            rows[uid] = changes[uid] = unit
    if changes:
        return _array(block[changes[uid].start:changes[uid].end] if uid in changes else raw[u.start:u.end]
                      for uid, u in rows.items())


def merge(plan, archive, raw, extra, delayed, unstamped, keep_zones=(), summary_lines=None, *, slots=None,
          retired_units=None):
    # Reparse pristine bytes. The earlier comparison may have normalized aircraft or removed slots.
    doc = _parse(raw)
    source = _parse(zlib.decompress(plan.source_mission))
    base = missionlinks.normalized(_base_doc(doc, plan.last_rule, extra, {}), slots)
    _check(all(k in source and k in base and _same(source[k], base[k]) for k in ("theatre", "trig", "trigrules")),
           "Map or original triggers changed.")
    missionlayout.check_player(doc, archive)
    zone_refs = set(keep_zones)
    layout = missionlayout._layout(doc, zone_refs)
    stock = {i: (loc, g) for i, loc, g in _records(source["coalition"])}
    local = {i: (loc, g) for i, loc, g in _records(doc["coalition"])}
    aligned = _validate_local(stock, local, plan, archive)

    edits, conflicts = [], []
    target = {}
    destinations = {}
    zones = {}
    changed = added = remapped = 0
    renumbered = set()
    if ("coalition",) in plan.replacements:
        block = b"mission=" + plan.replacements["coalition",]
        coalition = _parse(block)
        destinations = {(side, c["id"]): c for side, team in coalition.items() for c in team["country"].values()}
        target = {i: (loc, g, block[g.start:g.end]) for i, loc, g in _records(coalition)}
        section = b"mission=" + plan.replacements["triggers",]
        zones = {z["zoneId"]: (z, section[z.start:z.end]) for z in _parse(section)["zones"].values()}
    else:
        for path, text in plan.additions.items():
            g = _parse(b"mission=" + text)
            target[g["groupId"]] = ((path[1], _at(source, path[:4])["id"], path[4]), g, text)
        for path, text in plan.replacements.items():
            old = _at(source, path)
            if path[0] == "triggers":
                zones[old["zoneId"]] = _parse(b"mission=" + text), text
                continue
            gid = _at(source, path[:7])["groupId"]
            units = local.get(gid, (None, {}))[1].get("units", {})
            slot = next((i for i, u in units.items() if u["unitId"] == old["unitId"]), None)
            if slot is not None and _same(units[slot], old):
                edits.append((units[slot].start, units[slot].end, text))
                units[slot] = _parse(b"mission=" + text)
                changed += 1
            else:
                conflicts.append(old["name"])

    # Follow country IDs, never the source file's array indexes. Rebuild only touched buckets.
    countries = {(side, c["id"]): c for side, team in doc["coalition"].items() for c in team["country"].values()}
    touched = set()
    final = {i: (loc, g, None) for i, (loc, g) in local.items()}
    if ("coalition",) in plan.replacements:
        for original, (loc, old) in stock.items():
            incoming = target.get(original)
            if incoming and incoming[0] == loc and _same(old, incoming[1]):
                continue
            gid = original
            if original in aligned:
                # The exact template was matched above. Never edit the occupant of its old ID.
                old = aligned[original]
                gid = old["groupId"]
                if incoming:
                    where, group, text = incoming
                    if gid != original:
                        text = _assign_id(text, group, "groupId", gid, renumbered)
                    for i, unit in old["units"].items():
                        row = group["units"][i]
                        if row["unitId"] != unit["unitId"]:
                            text = _assign_id(text, row, "unitId", unit["unitId"], renumbered)
                    incoming = where, group, text
            if gid not in local or local[gid][0] != loc or not _same(local[gid][1], old):
                conflicts.append(old["name"])
                if not incoming or gid not in local:
                    continue
                # A local route or paint change leaves an independent country transfer intact.
                where, here = local[gid]
                destination = incoming[0] if where == loc else where
                literal = None
                if loc[2] == "vehicle":
                    current, units = here["units"], incoming[1]["units"]
                    merged = _ground_units(old["units"], current, units, raw, block)
                    if merged is not None:
                        literal = raw[here.start:current.start] + merged + raw[current.end:here.end]
                        here = _parse(b"mission=" + literal)
                if where != destination or literal is not None:
                    final[gid] = destination, here, literal
                    touched.update((where, destination))
                    changed += 1
                continue
            touched.add(loc)
            if incoming:
                final[gid] = incoming
                touched.add(incoming[0])
            else:
                del final[gid]
            changed += 1

    # The verified target may use the same integer in distinct group and unit namespaces.
    # Only collisions with objects already in the player's mission need fresh IDs.
    stock_units = {u["unitId"] for _, g in stock.values() for u in g["units"].values()}
    local_units = set()
    used, names = set(), set()
    for gid, (_, g) in local.items():
        for row, key in [(g, "groupId"), *((u, "unitId") for u in g["units"].values())]:
            name = row["name"].casefold()
            _check(name not in names or gid in stock, "Duplicate aircraft name.")
            names.add(name)
            used.add(row[key])
            if key == "unitId":
                local_units.add(row[key])
    fresh = max([*used, *stock, *target, *(u["unitId"] for _, g, _ in target.values() for u in g["units"].values())]) + 1
    for gid in sorted(target.keys() - stock.keys()):
        loc, g, text = target[gid]
        for row, key in [(g, "groupId"), *((u, "unitId") for u in g["units"].values())]:
            name = row["name"].casefold()
            _check(name not in names, "An incoming group or unit name is already in use.")
            names.add(name)
            # Keep source IDs that the release already shares across namespaces.
            uid = row[key]
            shared = (uid in stock_units and uid not in local if key == "groupId"
                      else uid in stock and uid not in local_units)
            if uid in used and not shared:
                text = _assign_id(text, row, key, fresh, renumbered)
                fresh += 1
                remapped += 1
        final[g["groupId"]] = loc, g, text
        touched.add(loc)
        added += 1

    if renumbered:
        # A reference in another release block would now resolve to the player's object.
        ids = rb"\b(?:" + b"|".join(sorted(renumbered)) + rb")\b"
        refs = rb'\["(?:groupId|unitId|missionUnitId|linkUnit|linkUnitId|helipadId|unit|group)"\]\s*=\s*' + ids
        _check(not any(re.search(refs, text) for _, _, text in final.values() if text is not None)
               and not any(re.search(ids, zlib.decompress(blob)) for k, blob in plan.blobs.items()
                           if k.lower().endswith(".lua") and k not in plan.prior_configs),
               "A release reference prevents reassignment of a conflicting ID.")
    created = {}
    for loc in sorted(touched):
        country = countries.get(loc[:2])
        if country is None:
            # DCS omits the country section until its first group is placed.
            side, cid, _ = loc
            _check(loc[:2] in destinations and layout[2].get(cid) == side, "Missing destination country for a release group.")
            country = countries[loc[:2]] = dict(id=cid, name=destinations[loc[:2]]["name"])
            listing = doc["coalition"][side]["country"]
            index = max(listing, default=0) + 1
            listing[index] = country
            created[loc[:2]] = [b'[%d]={["id"]=%d,["name"]="%s",' % (index, cid, country["name"].encode())]
        kind = loc[2]
        bucket = _groups(country, kind)
        rows = [(g, text) for where, g, text in final.values() if where == loc]
        body = _array(text if text is not None else raw[g.start:g.end] for g, text in rows)
        if kind in country:
            edits.append((bucket.start, bucket.end, body))
        else:
            section = b'["' + kind.encode() + b'"]={["group"]=' + body + b'},'
            if loc[:2] in created:
                created[loc[:2]].append(section)
            else:
                edits.append((country.start+1, country.start+1, section))
        country.setdefault(kind, {})["group"] = {i: g for i, (g, _) in enumerate(rows, 1)}
    for (side, _), parts in created.items():
        pos = doc["coalition"][side]["country"].start + 1
        edits.append((pos, pos, b"".join(parts) + b"},"))

    old_zones = {z["zoneId"]: z for z in source["triggers"]["zones"].values()}
    existing = doc["triggers"]["zones"]
    zone_keys = {z["zoneId"]: k for k, z in existing.items()}
    # DCS uses contiguous array slots. Compact only when actually deleting a zone.
    deleted, literals = set(), {}
    for zid, name in plan.removed_zones:
        if zid not in zone_keys:
            continue
        if zid in zone_refs or not _same(existing[zone_keys[zid]], old_zones[zid]):
            conflicts.append(name)
        else:
            deleted.add(zid)
            changed += 1
    for zid, (z, text) in zones.items():
        if _same(z, old_zones.get(zid)):
            continue
        if zid not in old_zones and zid not in zone_keys:
            k = max(existing, default=0)+1
            if not deleted:
                edits.append((existing.end-1, existing.end-1, b"\n[%d]=" % k + text + b","))
            existing[k] = z
        elif zid in zone_keys and _same(existing[zone_keys[zid]], old_zones.get(zid)):
            k = zone_keys[zid]
            if not deleted:
                edits.append((existing[k].start, existing[k].end, text))
            existing[k] = z
        else:
            _check(zid in old_zones, "New zone ID already in use.")
            conflicts.append(z["name"])
            continue
        literals[zid] = text
        changed += 1
    if deleted:
        rows = [existing[k] for k in sorted(existing) if existing[k]["zoneId"] not in deleted]
        edits.append((existing.start, existing.end,
                      _array(literals.get(z["zoneId"], raw[z.start:z.end]) for z in rows)))
        doc["triggers"]["zones"] = dict(enumerate(rows, 1))

    chunks, start = [], 0
    for i, j, text in sorted(edits, key=lambda e: e[0]):
        _check(start <= i, "Overlapping custom edits.")
        chunks.extend((raw[start:i], text))
        start = j
    result = b"".join([*chunks, raw[start:]])
    saved = _parse(result)
    timers = {}
    clean = missionlinks.normalized(_base_doc(saved, plan.last_rule, extra, timers), slots)
    for field in ("trig", "trigrules"):
        _check(_same(source[field], clean[field]), "Original trigger changed.")
    merged_layout = missionlayout._layout(saved)
    _check(timers == delayed and _same(saved, doc) and merged_layout[3] <= layout[3],
           "Custom copy did not match the reviewed changes.")
    if retired_units is not None:
        # Account for retained custom groups and IDs reassigned by an earlier update.
        retired_units.update(layout[4].keys() - merged_layout[4].keys())
    lines = [dict(msgid="New groups · {added} · Other release edits · {changed} · Reassigned IDs · {remapped}",
                  params=dict(added=added, changed=changed, remapped=remapped))]
    if unstamped:
        lines.append(dict(msgid="Missing Config stamps. The original settings match. The new copy restores the release stamps.",
                          params={}))
    if conflicts:
        names = ", ".join(sorted(conflicts)[:6]) + (" …" if len(conflicts) > 6 else "")
        lines.append(dict(msgid="Kept local changes ({count}) · {names}", params=dict(count=len(conflicts), names=names)))
    if summary_lines is not None:
        summary_lines[:] = lines
    return result, "\n".join(line["msgid"].format(**line["params"]) for line in lines)
