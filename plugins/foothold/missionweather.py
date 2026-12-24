"""Static DCS weather and time for release downloads. Never evaluate imported mission code."""
from __future__ import annotations

import io
import zipfile
from datetime import date

from . import configdoc, filesupdate, missionoptions

LAYERS = ("atGround", "at2000", "at8000")


def catalog(clouds, halos, crystals):
    return {
        "clouds": {p.name: {"label": p.readable_name_short or p.label,
                            "min": p.preset_alt_min, "max": p.preset_alt_max, "base": p.base}
                   for p in clouds if None not in (p.preset_alt_min, p.preset_alt_max, p.base)},
        "halos": {p.name: p.label for p in halos},
        "crystals": {p.name: p.label for p in crystals},
    }


def _number(value, low, high, *, integer=False):
    if (type(value) not in (float, int) or not low <= value <= high
            or (integer and int(value) != value)):
        raise ValueError(f"Expected a number from {low} to {high}.")
    return int(value) if integer else value


def _fog(raw):
    mode = raw.get("mode", 1)
    if mode == 1:
        return None
    if mode == 2:
        return {"mode": 2, "manual": None}
    frames = raw.get("manual")
    if isinstance(frames, dict):
        frames = [frames[i + 1] for i in range(len(frames))]
    if mode != 4 or not isinstance(frames, list) or not 1 <= len(frames) <= 10:
        raise ValueError("Manual fog needs 1–10 points.")
    points = []
    for frame in frames:
        offset = _number(frame["time"], 0, 2**31 - 1, integer=True)
        if (not points and offset != 0) or (points and offset <= points[-1]["time"]):
            raise ValueError("Fog must start at zero and use increasing times.")
        point = {"time": offset}
        for key, limit in (("visibility", 100000), ("thickness", 5000)):
            value = _number(frame[key], 0, limit)
            point[key] = max(100, value) if value else 0
        points.append(point)
    return {"mode": 4, "manual": points}


def _clouds(raw, temperature, choices, original):
    preset = raw.get("preset")
    if preset:
        if preset not in choices:
            raise ValueError("That cloud preset is unavailable on the destination node.")
        item = choices[preset]
        # Older releases can carry a base just outside the current node's preset.
        # Only the exact imported/saved pair can retain it.
        base = _number(raw["base"], 0, 15000)
        if original != [preset, base]:
            _number(base, item["min"], item["max"])
        thickness = _number(raw.get("thickness", 200), 0, 3360)
        density = _number(raw.get("density", 0), 0, 10, integer=True)
        precipitation = _number(raw.get("iprecptns", 0), 0, 4, integer=True)
    else:
        density = _number(raw["density"], 0, 10, integer=True)
        precipitation = _number(raw["iprecptns"], 0, 4, integer=True)
        base = _number(raw["base"], 300, 5000)
        thickness = _number(raw["thickness"], 200, 2000)
        if precipitation:
            if density < (9 if precipitation in (2, 4) else 5):
                raise ValueError("Precipitation requires density 5 or higher, and storms require 9.")
            if (precipitation <= 2 and temperature < 0) or (precipitation >= 3 and temperature > 0):
                raise ValueError("Choose rain at or above 0 °C and snow at or below 0 °C.")
    return {"preset": preset or None, "base": base, "thickness": thickness, "density": density,
            "iprecptns": precipitation}


def _weather(raw, choices, original):
    if raw.get("atmosphere_type", 0) or raw.get("type_weather", 0):
        raise ValueError("Only static DCS weather is supported.")
    if raw.get("enable_fog") and not raw.get("fog2"):
        raise ValueError("This mission uses legacy fog. Import DCS options separately.")
    temperature = _number(raw["season"]["temperature"], -50, 50)
    wind = {}
    for key in LAYERS:
        layer = raw["wind"][key]
        wind[key] = {"speed": _number(layer["speed"], 0, 50),
                     "dir": _number(layer["dir"], 0, 360) % 360}
    fog = _fog(raw.get("fog2") or {})
    dust = raw["enable_dust"]
    if type(dust) is not bool or (dust and fog):
        raise ValueError("Choose either dust or fog.")
    halo = raw.get("halo", {})
    preset = halo.get("preset", "off")
    crystal = None
    if preset not in ("off", "auto"):
        crystal = halo.get("crystalsPreset")
        if preset not in choices["halos"] or crystal not in choices["crystals"]:
            raise ValueError("That ice halo or crystal preset is unavailable on the destination node.")
    return {
        "clouds": _clouds(raw["clouds"], temperature, choices["clouds"], original),
        "season": {"temperature": temperature}, "wind": wind,
        "visibility": {"distance": _number(raw["visibility"]["distance"], 100, 100000)},
        "qnh": _number(raw["qnh"], 720, 790),
        "turbulence": _number(raw["turbulence"], 0, 6),
        "enable_dust": dust, "dust_density": _number(raw["dust_density"], 300, 20000) if dust else 0,
        "enable_fog": False, "fog2": fog, "halo": {"preset": preset, "crystalsPreset": crystal},
    }


def cloud_pair(data):
    sky = data.get("weather", {}).get("clouds", {})
    return [sky.get("preset"), sky.get("base")]


def profile(data, choices, *, original=None):
    """Project just the editable settings. Missing components keep their package values."""
    try:
        if not isinstance(data, dict) or not data or data.keys() - {"time", "date", "weather"}:
            raise ValueError("Select weather, date or start time.")
        result = {}
        if "time" in data:
            result["time"] = _number(data["time"], 0, 86399, integer=True)
        if "date" in data:
            result["date"] = date.fromisoformat(data["date"]).isoformat()
        if "weather" in data:
            result["weather"] = _weather(data["weather"], choices, original)
        return result
    except (AttributeError, KeyError, TypeError, IndexError, OverflowError) as error:
        raise ValueError("Invalid or incomplete weather profile.") from error


def builtins(choices):
    result = {}
    for name, sky, base, temp, speeds in (
        ("Clear & calm", None, 300, 20, (0, 0, 0)),
        ("Scattered & breezy", "Preset8", 5460, 15, (2, 8, 9)),
        ("Overcast & rain", "RainyPreset1", 900, 10, (8, 15, 25)),
    ):
        if sky and (sky not in choices["clouds"] or
                    not choices["clouds"][sky]["min"] <= base <= choices["clouds"][sky]["max"]):
            continue
        result[name] = profile({"weather": {
            "clouds": {"preset": sky, "base": base, "thickness": 200, "density": 0, "iprecptns": 0},
            "wind": {key: {"dir": direction if speed else 0, "speed": speed * 1852 / 3600}
                     for key, speed, direction in zip(LAYERS, speeds, (138, 286, 18))},
            "season": {"temperature": temp}, "visibility": {"distance": 80000},
            "qnh": 762, "turbulence": 0, "enable_dust": False, "halo": {"preset": "auto"},
            "fog2": {"mode": 2} if sky == "RainyPreset1" else None,
        }}, choices)
    return result


def _parts(data, keys):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        filesupdate._members(archive)
        raw = archive.read("mission")
    _, spans = missionoptions.root_spans(raw, b"mission", keys)
    if keys != spans.keys():
        raise ValueError("Missing mission weather, date or start time.")
    docs = {key: missionoptions._parse(raw[a:b].decode("utf-8"))
            for key, (a, b) in spans.items() if key != b"start_time"}
    return raw, spans, docs


def from_miz(data, choices):
    raw, spans, docs = _parts(data, {b"weather", b"date", b"start_time"})
    start, end = spans[b"start_time"]
    day = docs[b"date"].setting("block").value
    weather = docs[b"weather"].setting("block").value
    weather["turbulence"] = weather["groundTurbulence"] / 10
    data = {"time": float(raw[start:end]), "weather": weather,
            "date": date(day["Year"], day["Month"], day["Day"]).isoformat()}
    return profile(data, choices, original=cloud_pair(data))


def prepare(data, profiles):
    """Parse once and validate every edit before writing the first copy."""
    changes = []
    for item in profiles:
        edits = {}
        if "weather" in item:
            weather = item["weather"].copy()
            weather["groundTurbulence"] = weather.pop("turbulence") * 10
            edits[b"weather"] = weather
        if "date" in item:
            day = date.fromisoformat(item["date"])
            edits[b"date"] = {"Year": day.year, "Month": day.month, "Day": day.day}
        if "time" in item:
            edits[b"start_time"] = item["time"]
        changes.append(edits)
    raw, spans, docs = _parts(data, set().union(*changes))
    if b"weather" in docs:
        current = docs[b"weather"].setting("block").value
        if current.get("atmosphere_type") or current.get("type_weather"):
            raise ValueError("This package does not use static weather.")
    variants = []
    for edits in changes:
        patches = []
        for key, value in edits.items():
            text = str(value) if key == b"start_time" else missionoptions._patch(docs[key], value)
            patches.append((*spans[key], text.encode()))
        variants.append(sorted(patches, reverse=True))
    return raw, variants


def render(data, raw, patches):
    for start, end, value in patches:
        raw = raw[:start] + value + raw[end:]
    syntax = configdoc.check_syntax(raw.decode("utf-8-sig"))
    if not syntax.ok:
        raise ValueError(syntax.error)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return filesupdate.write_copy(archive, filesupdate._members(archive), {"mission": raw})
