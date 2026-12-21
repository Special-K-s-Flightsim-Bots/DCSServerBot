"""DCS mission options for a reviewed full download. Never execute archive Lua."""
from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass

from . import configdoc, filesupdate

# Match MissionOptionsSettings in the desktop Manager. String form values map to typed Lua.
_SWITCH = (("On", True), ("Off", False))
_F10_VIEWS = (("Map only", "optview_onlymap"), ("My aircraft", "optview_myaircraft"),
              ("Fog of war", "optview_allies"), ("Allies only", "optview_onlyallies"), ("All", "optview_all"))
_ROLES = {5: "Spectator", 1: "Pilot", 6: "Airboss/LSO", 2: "Forward observer",
          3: "Tactical commander", 4: "Observer"}
GROUPS = {
    "Map and visibility": (
        ("optionsView", "F10 view", _F10_VIEWS + (("Extended by role", "optview_extended"),)),
        ("labels", "Labels", (("No labels", 0), ("Full", 1), ("Abbreviated", 2), ("Symbol only", 3), ("Dot neutral", 4))),
        ("spottingDot", "Spotting dots", (("Off", 0), ("Auto", 3), ("1 pixel", 1), ("2 pixels", 2))),
        ("externalViews", "External views", _SWITCH),
        ("userMarks", "F10 map user marks", _SWITCH),
        ("padlock", "Padlock", _SWITCH),
        ("cockpitVisualRM", "Cockpit visual recon mode", _SWITCH),
        ("miniHUD", "Mini HUD", _SWITCH),
    ),
    "Flight and assistance": (
        ("easyFlight", "Simplified flight model", _SWITCH),
        ("immortal", "Immortal", _SWITCH),
        ("fuel", "Unlimited fuel", _SWITCH),
        ("weapons", "Unlimited weapons", _SWITCH),
        ("easyCommunication", "Easy communication", _SWITCH),
        ("radio", "Radio assists", _SWITCH),
        ("unrestrictedSATNAV", "Unrestricted SATNAV", _SWITCH),
        ("permitCrash", "Crash recovery", _SWITCH),
        ("wakeTurbulence", "Wake turbulence", _SWITCH),
        ("geffect", "G-effects", (("None", "none"), ("Reduced", "reduced"), ("Simulation", "realistic"))),
        ("accidental_failures", "Random system failures", _SWITCH),
        ("gWarmUp", "G warm-up in the air", _SWITCH),
    ),
    "Environment and overlays": (
        ("civTraffic", "Civil traffic", (("Off", ""), ("Low", "low"), ("Medium", "medium"), ("High", "high"))),
        ("birds", "Birds", ()),
        ("cockpitStatusBarAllowed", "Cockpit status bar", _SWITCH),
        ("RBDAI", "Battle damage assessment", _SWITCH),
    ),
    "Supercarrier": (("deck_crew", "Deck crew", _SWITCH), ("speakers_enabled", "1MC", _SWITCH)),
}
_CARRIER = {item[0] for item in GROUPS["Supercarrier"]}


def _code(value):
    return str(value).lower() if value != "" else "off"


_VALUES = {key: {_code(value): value for _, value in choices}
           for group in GROUPS.values() for key, _, choices in group}


def _validated(options):
    edits = {}
    if options.get("optionsView") == "optview_extended":
        options = dict(options)
        roles = {}
        for role in _ROLES:
            view = options.pop(f"f10.{role}.view", "")
            mask = options.pop(f"f10.{role}.mask", "")
            if view not in dict(_F10_VIEWS).values() or not isinstance(mask, str) or not re.fullmatch("[01]{15}", mask):
                raise ValueError("Choose a standard F10 view and 15 layers for each role.")
            roles[role] = {"f10ViewOption": view, "visibleUnitLayersMask": {
                bit: value == "1" for bit, value in enumerate(mask)}}
        edits["optionsViewExtended"] = roles
    for key, code in options.items():
        if key not in _VALUES or not isinstance(code, str):
            raise ValueError("Invalid DCS mission option.")
        if code == "player":
            edits[key] = None
        elif key == "birds" and re.fullmatch(r"[0-9]{1,4}", code) and int(code) <= 1000:
            edits[key] = int(code)
        elif code in _VALUES[key]:
            edits[key] = _VALUES[key][code]
        else:
            raise ValueError(f"Invalid DCS option for {key}.")
    return edits


# A release mission can contain millions of tokens. Locate only the requested direct
# table, skipping comments, strings and nested tables, then parse its small body.
_MARKERS = re.compile(
    rb"""--\[(=*)\[.*?\]\1\]|--[^\r\n]*|\[(=*)\[.*?\]\2\]|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[{}]"""
    rb"""|(?:\[\s*["'](forcedOptions|difficulty|weather|date|start_time)["']\s*\]"""
    rb"""|\b(forcedOptions|difficulty|weather|date|start_time)\b)\s*=\s*""", re.S)


@dataclass(frozen=True)
class Block:
    start: int
    end: int
    doc: configdoc.ConfigDocument


def _block(raw, root, key):
    offset, spans = root_spans(raw, root, {key})
    start, end = spans.get(key, (offset, offset))
    return Block(start, end, _parse(raw[start:end].decode("utf-8") or "{}"))


def root_spans(raw, root, keys):
    """Find requested top-level values in a single pass over a large mission."""
    header = re.match(rb"(?:\xef\xbb\xbf)?\s*" + root + rb"\s*=\s*\{", raw)
    if not header:
        raise ValueError("Expected a literal DCS table.")
    depth, pending, spans = 1, None, {}
    for token in _MARKERS.finditer(raw, header.end()):
        key = token[3] or token[4]
        if depth == 1 and key in keys:
            start = token.end()
            if pending or key in spans:
                raise ValueError("Duplicate mission setting.")
            if key == b"start_time":
                number = re.match(rb"\d+(?:\.\d+)?(?=\s*[,;}])", raw[start:start + 128])
                if not number:
                    raise ValueError("Expected a numeric mission start time.")
                spans[key] = (start, start + number.end())
            elif raw[start:start + 1] != b"{":
                raise ValueError("Expected one literal DCS option table.")
            else:
                pending = key
        elif token[0] == b"{":
            depth += 1
        elif token[0] == b"}":
            depth -= 1
            if depth == 1 and pending:
                spans[pending] = (start, token.end())
                pending = None
            if depth == 0:
                if not re.fullmatch(rb"(?:\s|;|--[^\n]*)*", raw[token.end():]):
                    raise ValueError("Unexpected content after the DCS table.")
                break
    if depth or pending:
        raise ValueError("Incomplete DCS option table.")
    return header.end(), spans


def _parse(body):
    doc = configdoc.parse("block = " + body)
    if "block" not in doc or not isinstance(doc.setting("block").value, dict):
        raise ValueError("Invalid DCS option table.")
    rows = doc.setting("block").rows
    if len({r.key for r in rows}) != len(rows):
        raise ValueError("Duplicate DCS option.")
    return doc


def inspect(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        filesupdate._members(archive)
        block = _block(archive.read("mission"), b"mission", b"forcedOptions")
        if not isinstance(block.doc.setting("block").value.get("Supercarrier", {}), dict):
            raise ValueError("Invalid Supercarrier options.")
        return block


def f10_roles(block, selected):
    if block is None:
        return []
    roles = block.doc.setting("block").value.get("optionsViewExtended", {})
    if not isinstance(roles, dict):
        return []
    result = []
    for role, name in _ROLES.items():
        existing = roles.get(role, {})
        if not isinstance(existing, dict):
            return []
        layers = existing.get("visibleUnitLayersMask", {})
        view = existing.get("f10ViewOption", "optview_all")
        if (not isinstance(layers, dict) or view not in dict(_F10_VIEWS).values()
                or any(not isinstance(layers.get(bit, True), bool) for bit in range(15))):
            return []
        mask = "".join("1" if layers.get(bit, True) else "0" for bit in range(15))
        result.append(dict(id=role, label=name, choices=_F10_VIEWS, original_view=view, original_mask=mask,
                           view=selected.get(f"f10.{role}.view", view), mask=selected.get(f"f10.{role}.mask", mask)))
    return result


def snapshot(block):
    """Represent all supported overrides, including absent entries, for a reusable preset."""
    if block is None:
        return {}
    values = block.doc.setting("block").value
    result = {}
    for key in _VALUES:
        source = values.get("Supercarrier", {}) if key in _CARRIER else values
        result[key] = _code(source[key]) if key in source else "player"
    if result["optionsView"] == "optview_extended":
        for role in f10_roles(block, {}):
            result[f"f10.{role['id']}.view"] = role["view"]
            result[f"f10.{role['id']}.mask"] = role["mask"]
    return result


def fields(block, selected):
    if block is None:
        return {}
    values = block.doc.setting("block").value
    result = {}
    for group, items in GROUPS.items():
        rows = []
        for key, label, choices in items:
            source = values.get("Supercarrier", {}) if key in _CARRIER else values
            current = source.get(key)
            text = next((name for name, value in choices if value == current), None)
            rows.append(dict(key=key, label=label, selected=selected.get(key, ""),
                             current=text or ("Player choice" if current is None else str(current)),
                             choices=[(name, _code(value)) for name, value in choices]))
        result[group] = rows
    return result


def _patch(doc, changes):
    """Edit only requested fields, preserving unknown keys in nested DCS tables."""
    block = doc.setting("block")
    rows = {r.key: r for r in block.rows}
    edits, additions = [], []
    for key, value in changes.items():
        row = rows.get(key)
        if isinstance(value, dict):
            literal = _patch(_parse(row.value_raw if row else "{}"), value)
            if key == "Supercarrier" and not _parse(literal).setting("block").rows:
                value = None
        elif value is not None:
            literal = configdoc._render_value(value)
        if value is None:
            if row:
                separator = re.match(r"\s*[,;]", doc.text[row.value_end:])
                edits.append((row.key_start, row.value_end + (separator.end() if separator else 0), ""))
            continue
        if row:
            edits.append((row.value_start, row.value_end, literal))
        else:
            additions.append(f'[{configdoc._render_value(key)}] = {literal}, ')
    if additions:
        edits.append((block.value_start + 1, block.value_start + 1, "".join(additions)))
    return doc._replace_spans(edits)[block.value_start:]


def _replace(raw, block, key, changes):
    body = _patch(block.doc, changes).encode()
    if block.start == block.end:
        body = b'["' + key + b'"] = ' + body + b", "
    result = raw[:block.start] + body + raw[block.end:]
    syntax = configdoc.check_syntax(result.decode("utf-8-sig"))
    if not syntax.ok:
        raise ValueError(syntax.error)
    return result


def apply(data, block, options):
    if block is None:
        raise ValueError("This mission does not support DCS option changes.")
    edits = _validated(options)
    carrier = {key: edits.pop(key) for key in _CARRIER if key in edits}
    if carrier:
        edits["Supercarrier"] = carrier
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = filesupdate._members(archive)
        replacements = {"mission": _replace(archive.read("mission"), block, b"forcedOptions", edits)}
        if edits.get("labels") is not None:
            raw = archive.read("options") if "options" in entries else b"options = {}"
            difficulty = _block(raw, b"options", b"difficulty")
            replacements["options"] = _replace(raw, difficulty, b"difficulty",
                                                {"labels": edits["labels"], "setGlobal": False})
        return filesupdate.write_copy(archive, entries, replacements)
