"""Manual updates only. Compare DCS groups by identity when the editor renumbers rows."""
import re
import zlib
from dataclasses import dataclass, field

from . import missionlayout
from .missionbatch import _at, _check, _parse, _differences


def _buckets(coalition):
    for side, team in coalition.items():
        for country in team["country"].values():
            for kind in ("plane", "helicopter", "static"):
                yield (side, country["id"], kind), country


def _groups(country, kind):
    return country.get(kind, {}).get("group", {})


def _aircraft(kind, group):
    if not group["units"] or (group.get("lateActivation") and
                              (kind == "static" or group.get("dynSpawnTemplate") is not True)):
        return False
    if kind == "static":
        return all(u.get("category") in ("Planes", "Helicopters") for u in group["units"].values())
    return all(u.get("skill") in ("Player", "Client") for u in group["units"].values())


def static_aircraft(coalition):
    return sum(_aircraft("static", g) for team in coalition.values() for c in team["country"].values()
               for g in _groups(c, "static").values())


def _plain_group(obj):
    # A new client slot must not be another route for running custom code.
    return all(k not in ("command", "script") and not (k == "id" and v in ("Script", "ScriptFile", "DoScript"))
               and (not isinstance(v, dict) or _plain_group(v)) for k, v in obj.items())


def _identities(coalition):
    for team in coalition.values():
        for country in team["country"].values():
            for kind in ("plane", "helicopter", "static", "vehicle", "ship"):
                for g in _groups(country, kind).values():
                    yield "groupId", g
                    for u in g["units"].values():
                        yield "unitId", u


def _client_points(before, after):
    # Keep the spawn point and existing tasks. DCS can insert automatic options
    # around CAP and EPLRS when a client template is saved again.
    error = "Changed client spawn point or tasks."
    _check(after and len(after) <= len(before) and _plain_group(after), error)
    old = before[1]["task"]["params"]["tasks"]
    first = after[1]
    tasks = first["task"]["params"]["tasks"]
    n = 1
    for i in range(1, len(tasks) + 1):
        task = tasks[i]
        _check(type(task["number"]) is int and task["number"] == i, error)
        if n in old and not any(_differences(old[n], dict(task, number=n))):
            n += 1
            continue
        action = task.get("params", {}).get("action", {})
        _check(task.get("auto") is True and task.get("enabled") is True and task["id"] == "WrappedAction"
               and action.get("id") == "Option" and action["params"]["name"] in (17, 18, 19, 21, 35), error)
    clean = dict(first, task=dict(first["task"], params=dict(first["task"]["params"], tasks=old)))
    _check(n == len(old)+1 and not any(_differences(before[1], clean)), error)
    j = 2
    for i in range(2, len(before) + 1):
        p = before[i]
        if j in after and not any(_differences(p, after[j])):
            j += 1
        else:
            _check(p.get("type") == p.get("action") == "Turning Point"
                   and p.get("task") == {"id": "ComboTask", "params": {"tasks": {}}},
                   "Removed a tasked waypoint.")
    _check(j == len(after)+1, "Changed client waypoints.")


@dataclass
class Roster:
    removed: dict = field(default_factory=dict)
    added: dict = field(default_factory=dict)
    templates: dict = field(default_factory=dict)
    routes: int = 0

    @property
    def counts(self):
        return (sum(len(g["units"]) for _, g, _ in self.added.values())
                + sum(len(extra) for _, _, extra, _ in self.templates.values()),
                sum(len(g["units"]) for _, g in self.removed.values()))

    def _clients(self, loc, original, group, raw):
        if (loc[2] == "static" or original.get("dynSpawnTemplate") is not True
                or not _aircraft(loc[2], original) or not _aircraft(loc[2], group)):
            return
        old, new = original["units"], group["units"]
        extra = [new[i] for i in range(len(old)+1, len(new)+1)]
        if extra:
            _check(all(u["skill"] == "Client" and _plain_group(u) for u in extra), "Invalid client addition.")
            group["units"] = {i: new[i] for i in old}
        before, after = original["route"]["points"], group["route"]["points"]
        changed = any(_differences(before, after))
        if changed:
            _client_points(before, after)
            group["route"]["points"] = before
            self.routes += 1
        if changed or extra:
            self.templates[group["groupId"]] = loc, original, extra, raw[group.start:group.end]

    def normalize(self, doc, raw, reference):
        """Restore only the permitted differences on the disposable comparison tree."""
        groups = missionlayout._layout(doc)[0]
        expected = dict(_buckets(reference))
        for loc, country in _buckets(doc["coalition"]):
            if loc not in expected:
                continue  # The normal fingerprint still rejects a changed country.
            kind = loc[2]
            before, local = _groups(expected[loc], kind), _groups(country, kind)
            for g in before.values():
                retained = groups.get(g["groupId"])
                if retained and retained[:3] == loc:
                    self._clients(loc, g, retained[3], raw)
            if before.keys() == local.keys() and all(local[i]["groupId"] == g["groupId"] for i, g in before.items()):
                continue
            _check(set(local) == set(range(1, len(local) + 1)), "Invalid aircraft group numbering.")
            existing = {g["groupId"] for g in before.values()}
            restored = {}
            for i, g in before.items():
                gid = g["groupId"]
                if gid in groups:
                    _check(groups[gid][:3] == loc, "Aircraft changed country or category.")
                    restored[i] = groups[gid][3]
                else:
                    _check(_aircraft(kind, g), "A required mission group was removed.")
                    self.removed[gid] = (loc, g)
                    restored[i] = g
            for g in local.values():
                gid = g["groupId"]
                if gid not in existing:
                    _check(_aircraft(kind, g) and _plain_group(g), "Unsupported new aircraft group.")
                    self.added[gid] = (loc, g, raw[g.start:g.end])
            if kind not in expected[loc]:
                _check(country[kind].keys() == {"group"}, "Unexpected category settings.")
                country.pop(kind)
            else:
                country.setdefault(kind, {})["group"] = restored
        _check(self.added or self.removed or self.templates, "Local groups, triggers or zones differ from the source.")

    def check(self, source, target, scripts):
        # Check both releases, including incoming CAP templates and locally deleted IDs.
        ids, names = set(), set()
        for coalition in (source, target):
            for key, row in _identities(coalition):
                ids.add((key, row[key]))
                names.add(row["name"].casefold())
        incoming = dict(_buckets(target))
        for gid, (loc, g, extra, _) in self.templates.items():
            same = next((v for v in _groups(incoming.get(loc, {}), loc[2]).values() if v["groupId"] == gid), None)
            _check(same is not None and not any(_differences(g, same)), "Release changed the client template.")
            for u in extra:
                _check(("unitId", u["unitId"]) not in ids and u["name"].casefold() not in names,
                       "Aircraft name or ID conflict.")
                names.add(u["name"].casefold())
        for loc, g, _ in self.added.values():
            _check(loc in incoming, "Aircraft country no longer available.")
            for key, row in [("groupId", g), *(("unitId", u) for u in g["units"].values())]:
                name = row["name"].casefold()
                _check((key, row[key]) not in ids and name not in names, "Aircraft name or ID conflict.")
            names.update(x["name"].casefold() for x in (g, *g["units"].values()))
        referenced = set()
        for gid, (loc, g) in self.removed.items():
            same = next((v for v in _groups(incoming.get(loc, {}), loc[2]).values() if v["groupId"] == gid), None)
            _check(same is not None and not any(_differences(g, same)), "The release changed a removed aircraft.")
            referenced.update(row["name"].encode() for row in (g, *g["units"].values()))
        if referenced:
            for body in scripts:
                for match in re.finditer(rb"""["']([^"'\r\n]+)["']""", body):
                    _check(match[1] not in referenced, "A script names a removed aircraft.")

    def apply_layout(self, block):
        """Only layout upgrades replace coalition. Apply changes after the loadout splices."""
        raw = b"mission=" + block
        coalition = _parse(raw)
        edits = []
        for loc, country in _buckets(coalition):
            kind = loc[2]
            groups = _groups(country, kind)
            added = [value for where, _, value in self.added.values() if where == loc]
            kept = [g for _, g in sorted(groups.items()) if g["groupId"] not in self.removed]
            if not added and len(kept) == len(groups) and not any(g["groupId"] in self.templates for g in kept):
                continue
            values = [self.templates[g["groupId"]][3] if g["groupId"] in self.templates
                      else raw[g.start:g.end] for g in kept] + added
            body = b"{" + b"".join(b"\n[%d]=" % i + value + b"," for i, value in enumerate(values, 1)) + b"\n}"
            if kind in country:
                edits.append((groups.start, groups.end, body))
            else:
                edits.append((country.start + 1, country.start + 1, b'["' + kind.encode() + b'"]={["group"]=' + body + b'},'))
        for i, j, body in sorted(edits, reverse=True):
            raw = raw[:i] + body + raw[j:]
        return raw[len(b"mission="):]


def reference_pair(plan):
    source = _parse(zlib.decompress(plan.source_mission))["coalition"]
    block = plan.replacements.get(("coalition",))
    if block:
        return source, _parse(b"mission=" + block)
    # Classic releases only append CAP groups. Ground edits remain fingerprinted separately.
    target = {}
    for side, team in source.items():
        countries = {i: dict(c) for i, c in team["country"].items()}
        target[side] = dict(team, country=countries)
    for path, group in plan.additions.items():
        country = _at(target, path[1:4])
        kind = path[4]
        country[kind] = dict(country[kind], group=dict(country[kind]["group"]))
        country[kind]["group"][path[-1]] = _parse(b"mission=" + group)
    return source, target
