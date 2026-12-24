"""Shared web Manager profiles in the console's configuration directory."""
from __future__ import annotations

import json
from hashlib import sha256
from threading import Lock

from . import missionoptions, missionweather

_LOCK = Lock()
STALE = "Saved settings changed. Reload the mission review before continuing."
_DEFAULTS = {
    "permitCrash": "false", "externalViews": "true", "optionsView": "optview_allies", "labels": "0",
    "easyFlight": "false", "immortal": "false", "fuel": "false", "weapons": "false",
    "easyCommunication": "false", "radio": "false", "unrestrictedSATNAV": "true", "padlock": "false",
    "wakeTurbulence": "false", "geffect": "realistic", "accidental_failures": "false", "miniHUD": "false",
    "cockpitVisualRM": "false", "userMarks": "true", "civTraffic": "off", "birds": "0",
    "cockpitStatusBarAllowed": "false", "deck_crew": "true", "speakers_enabled": "true",
    "spottingDot": "player", "RBDAI": "player", "gWarmUp": "player",
}


def _revision(item):
    return sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()


def _read(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"weather": {}, "options": {}}
    if not isinstance(data, dict) or not all(isinstance(data.get(k), dict) for k in ("weather", "options")):
        raise ValueError("Invalid Foothold profile library.")
    return data


def _tag(profile, choices):
    tag = "Time"
    if "weather" in profile:
        sky = profile["weather"]["clouds"]
        if sky["preset"]:
            label = choices["clouds"].get(sky["preset"], {}).get("label", "").lower()
            tag = next((code for key, code in (("scattered", "SCT"), ("broken", "BKN"),
                                              ("overcast", "OVC"), ("rain", "RA")) if key in label), "WX")
            if "rain" in label and tag != "RA":
                tag += "_RA"
        else:
            tag = "CUSTOM" if sky["density"] else "CLR"
    if "time" in profile:
        tag += "_Day" if 6 <= profile["time"] / 3600 < 18 else "_Night"
    return tag


def library(path, choices):
    data = _read(path)
    builtins = {"weather": missionweather.builtins(choices), "options": {"Foothold defaults": _DEFAULTS}}
    result = {}
    for kind, defaults in builtins.items():
        items = []
        for name, value in (defaults | data[kind]).items():
            item = dict(name=name, value=value, system=name in defaults, revision=_revision(value))
            if kind == "weather":
                item["tag"] = _tag(value, choices)
                try:
                    item["value"] = missionweather.profile(value, choices, original=missionweather.cloud_pair(value))
                except ValueError as error:
                    item["error"] = str(error)
            items.append(item)
        result[kind] = items
    return result


def save(path, choices, kind, name, value, original="", revision="", *, remove=False, imported=None):
    from core.utils.configwrite import _atomic_write

    if kind not in ("weather", "options") or not name or len(name) > 48 or not name.isprintable():
        raise ValueError("Choose a name of up to 48 characters.")
    if kind == "options" and not remove:
        if not isinstance(value, dict) or not missionoptions._VALUES.keys() <= value.keys():
            raise ValueError("Incomplete mission options preset.")
        missionoptions._validated(value)
    with _LOCK:
        data = _read(path)
        items = data[kind]
        if original or remove:
            if original not in items or _revision(items[original]) != revision:
                raise ValueError(STALE)
            if kind == "weather":
                imported = missionweather.cloud_pair(items[original])
            del items[original]
        if not remove:
            if kind == "weather":
                value = missionweather.profile(value, choices, original=imported)
            reserved = ("Clear & calm", "Scattered & breezy", "Overcast & rain") if kind == "weather" else (
                "Foothold defaults", "Mission package", "Custom settings", "custom")
            if name.casefold() in {key.casefold() for key in (*reserved, *items)}:
                raise ValueError("That name is already in use.")
            items[name] = value
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return library(path, choices)


def outputs(library, selected, base):
    if not isinstance(selected, list) or not 1 <= len(selected) <= 5:
        raise ValueError("Choose one to five profiles.")
    available = {item["name"]: item for item in library["weather"]}
    counts, result = {}, {}
    for entry in selected:
        name = entry.get("name") if isinstance(entry, dict) else None
        item = available.pop(name, None) if isinstance(name, str) else None
        if not item or entry.get("revision") != item["revision"]:
            raise ValueError(STALE)
        if item.get("error"):
            raise ValueError(item["error"])
        tag = item["tag"]
        counts[tag] = count = counts.get(tag, 0) + 1
        suffix = "" if count == 1 else f" ({count})"
        result[f"{base[:-4]}_{tag}{suffix}.miz"] = item["value"]
    return result
