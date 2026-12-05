"""Airfield positions from a terrain's ``beacons.lua``.

``beacons.lua`` is the one part of a theatre DCS ships unencrypted: every ILS/RSBN/VOR site
with its ``position = {x, y, z}`` in DCS metres. The airfields are the only picture of where
a map's activity sits, so they place the theatre square and draw the airfield layer.
"""

from __future__ import annotations

import re
from pathlib import Path

__all__ = ["parse_beacons", "parse_towns"]

#: ``display_name`` … ``beaconId = 'airfield<field>_<site>'`` … ``position = {x, y, z}``; one
#: match per beacon site, grouped by display name into airfields.
_BEACON = re.compile(
    r"display_name\s*=\s*_?\('(?P<name>[^']+)'\).*?"
    r"beaconId\s*=\s*'(?P<bid>airfield(?P<num>[0-9]+)_(?P<idx>[0-9]+))';.*?"
    r"position\s*=\s*\{\s*(?P<x>-?[\d.]+)\s*,\s*(?P<y>-?[\d.]+)\s*,\s*(?P<z>-?[\d.]+)\s*\}",
    re.S,
)

#: one town row of ``Map/towns.lua``: a name and its own latitude/longitude.
_TOWN = re.compile(r"\[\"(?P<name>[^\"]+)\"\]\s*=\s*\{\s*latitude\s*=\s*(?P<lat>-?[\d.]+)\s*,"
                   r"\s*longitude\s*=\s*(?P<lon>-?[\d.]+)")


def parse_beacons(path: Path) -> list[dict]:
    """Airfield centres from ``beacons.lua``: the mean of that airfield's beacons.

    A beacon file carries ILS/RSBN/VOR sites a few kilometres apart around each
    runway, so the mean of the sites that share an airfield id is the airfield.
    """
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    entries = []
    for block in _BEACON.finditer(text):
        entries.append(
            {
                "name": block.group("name"),
                "airfield": int(block.group("num")),
                "x": float(block.group("x")),
                "z": float(block.group("z")),
            }
        )
    groups: dict[str, list[dict]] = {}
    for entry in entries:
        groups.setdefault(entry["name"], []).append(entry)
    airbases = []
    for name, items in sorted(groups.items()):
        airbases.append(
            {
                "name": name,
                "x": sum(i["x"] for i in items) / len(items),
                "z": sum(i["z"] for i in items) / len(items),
                "beacons": len(items),
            }
        )
    return airbases


def parse_towns(path: Path) -> list[dict]:
    """Town positions from a terrain's ``Map/towns.lua``, as WGS84 degrees.

    Some terrains ship an EMPTY ``beacons.lua`` (Normandy, TheChannel, MarianasWWII), so the
    airfields cannot place them. Every terrain carries its towns with real coordinates, which is
    the next plain source: a map's inhabited area is a fair statement of where its action is.
    """
    text = Path(path).read_text(encoding="utf-8", errors="replace") if Path(path).is_file() else ""
    return [
        {"name": match.group("name"), "lat": float(match.group("lat")),
         "lon": float(match.group("lon"))}
        for match in _TOWN.finditer(text)
    ]
