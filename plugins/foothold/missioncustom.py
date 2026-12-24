"""Manual custom copies. Apply verified release edits to the player's own mission."""
import re
import zlib

from . import missionlayout
from .missionbatch import (_at, _base_doc, _check, _differences, _parse, _trigger_edits,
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


def _validate_local(stock, local, plan, archive):
    old_units = {u["unitId"]: (gid, u) for gid, (_, g) in stock.items() for u in g["units"].values()}
    missing = {g["name"].encode() for gid, (_, g) in stock.items() if gid not in local}
    present = {u["unitId"] for _, g in local.values() for u in g["units"].values()}
    missing.update(u["name"].encode() for uid, (_, u) in old_units.items() if uid not in present)
    if missing:
        for files, read in ((archive.namelist(), archive.read), (plan.blobs, lambda k: zlib.decompress(plan.blobs[k]))):
            for name in files:
                if name.lower().endswith(".lua") and name not in plan.prior_configs:
                    for m in re.finditer(rb"""["']([^"'\r\n]+)["']""", read(name)):
                        _check(m[1] not in missing, "A script names a removed group or unit.")
    for gid, (loc, g) in local.items():
        origin, old = stock.get(gid, (loc, {}))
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


def _array(values):
    return b"{" + b"".join(b"\n[%d]=" % i + text + b"," for i, text in enumerate(values, 1)) + b"\n}"


def merge(plan, archive, raw, extra, delayed, unstamped):
    # Reparse pristine bytes. The earlier comparison may have normalized aircraft or removed slots.
    doc = _parse(raw)
    source = _parse(zlib.decompress(plan.source_mission))
    base = _base_doc(doc, plan.last_rule, extra, {})
    _check(all(k in source and k in base and _same(source[k], base[k]) for k in ("theatre", "trig", "trigrules")),
           "Map or original triggers changed.")
    missionlayout.check_player(doc, archive)
    layout = missionlayout._layout(doc)
    stock = {i: (loc, g) for i, loc, g in _records(source["coalition"])}
    local = {i: (loc, g) for i, loc, g in _records(doc["coalition"])}
    _validate_local(stock, local, plan, archive)

    edits, conflicts = [], []
    highest = _trigger_edits(raw, doc, plan, edits)
    target = {}
    zones = {}
    changed = added = remapped = 0
    if ("coalition",) in plan.replacements:
        block = b"mission=" + plan.replacements["coalition",]
        target = {i: (loc, g, block[g.start:g.end]) for i, loc, g in _records(_parse(block))}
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
        for gid, (loc, old) in stock.items():
            incoming = target.get(gid)
            if incoming and incoming[0] == loc and _same(old, incoming[1]):
                continue
            if gid not in local or local[gid][0] != loc or not _same(local[gid][1], old):
                conflicts.append(old["name"])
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
    used, names = set(), set()
    for gid, (_, g) in local.items():
        for row, key in [(g, "groupId"), *((u, "unitId") for u in g["units"].values())]:
            name = row["name"].casefold()
            _check(name not in names or gid in stock, "Duplicate aircraft name.")
            names.add(name)
            used.add(row[key])
    fresh = max([*used, *stock, *target, *(u["unitId"] for _, g, _ in target.values() for u in g["units"].values())]) + 1
    renumbered = set()
    for gid in sorted(target.keys() - stock.keys()):
        loc, g, text = target[gid]
        for row, key in [(g, "groupId"), *((u, "unitId") for u in g["units"].values())]:
            name = row["name"].casefold()
            _check(name not in names, "An incoming group or unit name is already in use.")
            names.add(name)
            if row[key] in used:
                # Remap only a standalone definition. Never retarget another unit's references.
                old = str(row[key]).encode()
                _check(len(re.findall(rb"\b" + old + rb"\b", text)) == 1, "Incoming ID has additional references.")
                text, n = re.subn(rb'(\["' + key.encode() + rb'"\]\s*=\s*)' + old + rb'\b',
                                  lambda m: m[1] + str(fresh).encode(), text)
                _check(n == 1, "Ambiguous incoming ID.")
                renumbered.add(old)
                row[key] = fresh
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
    for loc in sorted(touched):
        country = countries.get(loc[:2])
        _check(country is not None, "Missing destination country for a release group.")
        kind = loc[2]
        bucket = _groups(country, kind)
        rows = [(g, text) for where, g, text in final.values() if where == loc]
        body = _array(text if text is not None else raw[g.start:g.end] for g, text in rows)
        if kind in country:
            edits.append((bucket.start, bucket.end, body))
        else:
            edits.append((country.start+1, country.start+1, b'["' + kind.encode() + b'"]={["group"]=' + body + b'},'))
        country.setdefault(kind, {})["group"] = {i: g for i, (g, _) in enumerate(rows, 1)}
    old_zones = {z["zoneId"]: z for z in source["triggers"]["zones"].values()}
    existing = doc["triggers"]["zones"]
    zone_keys = {z["zoneId"]: k for k, z in existing.items()}
    for zid, (z, text) in zones.items():
        if _same(z, old_zones.get(zid)):
            continue
        if zid not in old_zones and zid not in zone_keys:
            k = max(existing, default=0)+1
            edits.append((existing.end-1, existing.end-1, b"\n[%d]=" % k + text + b","))
            existing[k] = z
        elif zid in zone_keys and _same(existing[zone_keys[zid]], old_zones.get(zid)):
            k = zone_keys[zid]
            edits.append((existing[k].start, existing[k].end, text))
            existing[k] = z
        else:
            _check(zid in old_zones, "New zone ID already in use.")
            conflicts.append(z["name"])
            continue
        changed += 1

    chunks, start = [], 0
    for i, j, text in sorted(edits, key=lambda e: e[0]):
        _check(start <= i, "Overlapping custom edits.")
        chunks.extend((raw[start:i], text))
        start = j
    result = b"".join([*chunks, raw[start:]])
    saved = _parse(result)
    timers = {}
    clean = _base_doc(saved, plan.last_rule, extra, timers)
    keys = plan.rule.change.get("layout", {}).get("keys", {})
    for field in ("trig", "trigrules"):
        for path in _differences(source[field], clean[field]):
            value = _at(source[field], path)
            _check(isinstance(value, str) and _at(clean[field], path) == re.sub(
                r"\bResKey_Action_[0-9]+\b", lambda m: keys.get(m[0], m[0]), value), "Original trigger changed.")
        doc[field] = saved[field]
    if highest:
        doc["maxDictId"] = max(doc["maxDictId"], highest)
    _check(timers == delayed and _same(saved, doc) and missionlayout._layout(saved)[3] <= layout[3],
           "Custom copy did not match the reviewed changes.")
    summary = f"New groups · {added} · Other release edits · {changed} · Reassigned IDs · {remapped}"
    if unstamped:
        summary += "\nMissing Config stamps. The original settings match. The new copy restores the release stamps."
    if conflicts:
        summary += f"\nKept local changes ({len(conflicts)}) · " + ", ".join(sorted(conflicts)[:6])
        if len(conflicts) > 6:
            summary += " …"
    return result, summary
