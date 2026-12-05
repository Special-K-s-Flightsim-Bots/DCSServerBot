"""Manifests for tests: the bake derives one from a terrain, so the tests do too.

The airfields below are Caucasus' own, read once from a DCS install's ``Mods/terrains/Caucasus/
Beacons.lua`` (DCS metres, east/north in the grid's axes). Nothing here is a shipped manifest: a
manifest is generated beside the tiles it describes, and a test that needs one builds it the same
way the bake does.
"""

from __future__ import annotations

from services.radar.manifest import build_manifest, positions_digest

#: Caucasus airfield positions, (name, x, z) in DCS metres.
CAUCASUS_AIRFIELDS = [
    ('Anapa-Vityazevo', -5410.9, 243130.1),
    ('Batumi', -356031.5, 617752.2),
    ('Beslan', -148500.0, 841695.1),
    ('Gelendzhik', -50586.5, 298330.8),
    ('Gudauta', -198344.6, 517357.0),
    ('Kobuleti', -318451.8, 634259.6),
    ('Krasnodar-Center', 11607.1, 368061.1),
    ('Krasnodar-Pashkovsky', 7299.2, 387519.6),
    ('Krymsk', -6575.5, 294394.2),
    ('Kutaisi', -285114.8, 683058.4),
    ('Maykop-Khanskaya', -26335.0, 458178.4),
    ('MineralnyeVody', -51145.9, 705474.6),
    ('Mozdok', -83523.6, 834178.9),
    ('Nalchik', -123888.4, 761888.2),
    ('Senaki-Kolkhi', -281660.1, 645796.2),
    ('Sochi-Adler', -164857.5, 461611.3),
    ('Sukhumi-Babushara', -222571.7, 568363.1),
    ('Tbilisi-Lochini', -315539.6, 896204.2),
    ('Vaziani', -319024.8, 903143.0),
]


def _as_points() -> list[dict]:
    return [{"name": name, "x": x, "z": z} for name, x, z in CAUCASUS_AIRFIELDS]


def caucasus_manifest(**kwargs) -> dict:
    """A valid Caucasus manifest, built exactly as the bake builds one."""
    return build_manifest("Caucasus", _as_points(), **kwargs)


#: A frozen Caucasus grid, the shape the page's camera and the probes were written against. It is a
#: TEST expectation, not a shipped manifest: the page tests must not move when a derivation detail
#: changes, or a camera fits differently and an overlay test fails for a reason that is not a bug.
PROBE_MANIFEST = {
    "theatre": "Caucasus",
    "theatre_id": "Caucasus",
    "title": "Caucasus",
    "projection": {"proj": "tmerc", "lon_0": 33.0, "x_0": -99516.99999766012,
                   "y_0": -4998115.000001914, "k_0": 0.9996, "ellps": "WGS84",
                   "lat_0": 0.0, "units": "m", "axis": "neu"},
    "axes": {"x": "north", "z": "east"},
    "bounds": {"min_x": -560000, "max_x": 262144, "min_z": -163840, "max_z": 884736},
    "origin": {"x": 262144, "z": -163840},
    "extent": 1048576,
    "tile_px": 256,
    "levels": [0, 1, 2, 3, 4, 5, 6],
    "format": "png",
    "evidence": {"source": "beacons.lua", "points": len(CAUCASUS_AIRFIELDS),
                 "sha256": positions_digest(_as_points())},
    "source": {
        "name": "OpenStreetMap coastline, roads and places; Mapzen terrain tiles",
        "url": "https://www.openstreetmap.org/copyright",
        "licence": "ODbL-1.0",
        "attribution": ("© OpenStreetMap contributors (ODbL-1.0); relief from "
                        "Mapzen/Amazon elevation tiles (CC BY 4.0), derived from SRTM"),
        "built": "2026-01-01",
        "tool": "tests/radar_fixtures.py",
        "layers": {"positions": "beacons.lua"},
    },
}
