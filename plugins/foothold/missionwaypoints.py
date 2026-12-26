"""Merge approved scalar waypoint changes and the custom formations they reference."""
from dataclasses import dataclass
import re

from .missionbatch import _check, _differences, _parse


ROOT_FIELD = "customFormations"
FORMATION_FIELDS = ("action", "formation_template")
PROTECTED = {"x", "y", "alt", "alt_type", "type", "task", "tasks", "linkUnit",
             "airdrome", "helipad", "group", "unit", "zone", "properties"}


class WaypointReviewError(ValueError):
    """Keep mission data separate from text until the Web Manager renders the message."""

    def __init__(self, msgid: str, **params: str):
        super().__init__(msgid.format(**params))
        self.sentence = {"msgid": msgid, "params": params}


def same(a, b):
    return next(_differences(a, b), None) is None


def property_change(name, before, after):
    scalar = (str, bool, int, float, type(None))
    return (re.fullmatch(r"[a-zA-Z0-9_]{1,80}", name) and not name.lower().endswith("id")
            and name not in PROTECTED and type(before) in scalar and type(after) in scalar
            and (before is None or after is None or type(before) is type(after)
                 or type(before) in (int, float) and type(after) in (int, float)))


@dataclass(frozen=True)
class Waypoint:
    group_id: int
    identity: tuple
    index: int
    position: tuple
    single_point: bool
    fields: tuple
    units: frozenset
    target_position: tuple


@dataclass(frozen=True)
class Formation:
    name: str
    before: dict | None
    after: dict
    literal: bytes


def groups(doc):
    return {group["groupId"]: (side, country["id"], group["name"], group)
            for side, team in doc["coalition"].items()
            for country in team["country"].values()
            for group in country.get("vehicle", {}).get("group", {}).values()}


def roster(group):
    return frozenset((unit["unitId"], unit["name"], unit["type"]) for unit in group["units"].values())


def position(point):
    return tuple(point.get(key) for key in ("x", "y", "type"))


def _definitions(doc):
    result = {}
    definitions = doc.get(ROOT_FIELD, {})
    _check(isinstance(definitions, dict) and len(definitions) <= 4096, "Invalid custom formation table.")
    for key, definition in definitions.items():
        _check(type(key) is int and key > 0 and isinstance(definition, dict)
               and definition.keys() == {"name", "positions"}, "Invalid custom formation record.")
        name, positions = definition["name"], definition["positions"]
        _check(isinstance(name, str) and 0 < len(name) <= 200 and not any(ord(c) < 32 for c in name)
               and name not in result, "Invalid or duplicate custom formation name.")
        _check(isinstance(positions, dict) and 0 < len(positions) <= 4096 and
               all(type(i) is int and i > 0 and isinstance(p, dict) and p.keys() == {"x", "y", "heading"}
                   and all(type(v) in (int, float) for v in p.values()) for i, p in positions.items()),
               "Invalid custom formation positions.")
        result[name] = key, definition
    return result


def formation_changes(before, after, target, changed_points):
    old, new = _definitions(before), _definitions(after)
    _check(old.keys() <= new.keys(), "Removed custom formation definition.")
    changed = {name for name, (_, table) in new.items() if not same(old.get(name, (None, None))[1], table)}
    if changed:
        referenced = {point.get("formation_template")
                      for _, _, kind, group in target.values() if kind == "vehicle"
                      for point in group.get("route", {}).get("points", {}).values()
                      if point.get("action") == "Custom"}
        _check(changed <= referenced, "Unreferenced custom formation change.")
    for change in changed_points:
        if not any(field in FORMATION_FIELDS for field, _, _ in change.fields):
            continue
        point = target[change.group_id][3]["route"]["points"][change.index]
        if point.get("action") == "Custom":
            name = point.get("formation_template")
            _check(isinstance(name, str) and name in new, "Missing custom formation definition.")
            changed.add(name)
    return [(name, old.get(name, (None, None))[1], new[name][1]) for name in sorted(changed)]


def _set(table, name, value):
    if value is None:
        table.pop(name, None)
    else:
        table[name] = value


@dataclass(frozen=True)
class WaypointMerge:
    waypoints: tuple[Waypoint, ...]
    formations: tuple[Formation, ...]

    def normalized(self, doc):
        """Ignore only the reviewed fields during the existing review."""
        self.apply(doc, None)
        return self.without_formations(doc)

    def without_formations(self, doc):
        return {k: v for k, v in doc.items() if k != ROOT_FIELD} if self.formations else doc

    def apply(self, doc, raw, *, review=None):
        """Check each matched field, then splice on output or normalize for review."""
        edits, additions = [], []
        found = groups(doc) if self.waypoints else {}
        for change in self.waypoints:
            group = found.get(change.group_id)
            if not group or (group[0], group[2]) != (change.identity[0], change.identity[2]):
                raise WaypointReviewError("Ground waypoint group identity differs: {group}", group=change.identity[2])
            units = roster(group[3])
            # A DCS editor rename does not change the unit ID or type. Never target by group name alone.
            prior_units = {(uid, kind) for uid, _, kind in change.units}
            if not any((uid, kind) in prior_units for uid, _, kind in units):
                raise WaypointReviewError("Ground waypoint group identity differs: {group}", group=change.identity[2])
            if review is not None and units != change.units:
                review.changed_rosters.add(group[2])
            points = group[3].get("route", {}).get("points", {})
            point = points.get(change.index)
            if (not point or not same(point.get("type"), change.position[2])
                    or not (change.single_point and len(points) == 1
                            or raw is not None and position(point) == change.target_position
                            or all(same(a, b) for a, b in zip(position(point), change.position)))):
                raise WaypointReviewError("Ground waypoint position or type differs: {group}", group=change.identity[2])
            fields = _parse(b"mission=" + raw[point.start:point.end], root_spans=True).fields if raw is not None else {}
            if review is not None and any(not same(point.get(k), after) for k, _, after in change.fields):
                review.waypoints += 1
            for name, before, after in change.fields:
                local = point.get(name)
                if not (same(local, before) or same(local, after)):
                    raise WaypointReviewError("Ground waypoint conflict: {group} / {field}",
                                              group=change.identity[2], field=name)
                value = before if raw is None else after
                if raw is not None and not same(local, value):
                    _edit_field(edits, point, fields, name, value)
                _set(point, name, value)
        if self.formations:
            current = doc.get(ROOT_FIELD)
            definitions = _definitions(doc)
            index = max(current, default=0) if current is not None else 0
            _check(len(definitions) + sum(f.name not in definitions for f in self.formations) <= 4096,
                   "Invalid custom formation table.")
            for formation in self.formations:
                key, existing = definitions.get(formation.name, (None, None))
                if not (same(existing, formation.before) or same(existing, formation.after)):
                    raise WaypointReviewError("Custom formation conflict: {formation}", formation=formation.name)
                if raw is None or same(existing, formation.after):
                    continue
                if key is not None:
                    edits.append((existing.start, existing.end, formation.literal))
                    current[key] = formation.after
                else:
                    index += 1
                    _check(index < 10**15, "Custom formation index exhausted.")
                    additions.append(b"\n[%d]=" % index + formation.literal + b",")
                    doc.setdefault(ROOT_FIELD, {})[index] = formation.after
            if additions:
                part = b"".join(additions)
                offset, text = (doc.start + 1, b'["customFormations"]={' + part + b'\n},') if current is None \
                    else (current.start + 1, part)
                edits.append((offset, offset, text))
        if raw is None or not edits:
            return raw
        parts, start = [], 0
        for left, right, value in sorted(edits, key=lambda edit: (edit[0], edit[1])):
            _check(start <= left <= right, "Overlapping ground waypoint edits.")
            parts.extend((raw[start:left], value))
            start = right
        result = b"".join([*parts, raw[start:]])
        _check(same(_parse(result), doc), "Ground waypoint merge changed unexpected mission data.")
        return result


def _edit_field(edits, point, fields, name, value):
    offset = point.start - len(b"mission=")
    if name in fields:
        left, right, value_left, value_right = fields[name]
        edits.append((offset + left, offset + right, b"") if value is None
                     else (offset + value_left, offset + value_right, _literal(value)))
    elif value is not None:
        edits.append((point.start+1, point.start+1, b'\n["' + name.encode() + b'"]=' + _literal(value) + b","))


def _literal(value):
    if isinstance(value, str):
        return b'"' + value.encode() + b'"'
    if type(value) is bool:
        return b"true" if value else b"false"
    return repr(value).encode("ascii")
