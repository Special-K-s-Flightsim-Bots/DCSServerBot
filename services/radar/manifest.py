"""Build a theatre manifest from a terrain's airfields.

The manifest describes the square a theatre's tiles cover, in DCS metres: ``origin`` is its
north-west corner, ``extent`` its side. DCS stores neither — the airfields give the area away,
so the outermost ones are taken, a leeway is added, and the result is snapped to the
power-of-two square and tile grid the reader requires.

The projection is NOT derived here: its constants live in
:mod:`services.radar.projection`, one line per theatre, and a theatre that table does not know
is refused before anything is written.
"""

from __future__ import annotations

import hashlib
import json
import math
import time

from services.radar.grid import validate_manifest
from services.radar.projection import THEATRES, THEATRE_ALIASES, projection_for, tmerc_forward

__all__ = [
    "DEFAULT_LEEWAY",
    "DEFAULT_LEVELS",
    "TILE_PX",
    "build_manifest",
    "canonical_name",
    "grid_from_airbases",
    "points_from_towns",
    "positions_digest",
    "same_map",
    "square_side",
]

#: Metres of margin kept around the outermost airfield. A map's ground reaches beyond its
#: airfields — a carrier group's operating box, a border strip — so the square is not cut to
#: the last runway.
DEFAULT_LEEWAY = 50_000.0

#: The zoom levels a new manifest starts with; the page reads them from the manifest.
DEFAULT_LEVELS = [0, 1, 2, 3, 4, 5, 6]

TILE_PX = 256

#: The version of the tile CUTTER, not of the map. Bumped whenever a change makes tiles cut by the
#: previous version wrong or misleading — a stored manifest carrying another recipe is stale, so
#: every theatre is cut once more instead of keeping tiles the current code would not produce.
#: 3: airfields and place names left the picture and became manifest data, and the baked point
#:    markers went with them — tiles from 2 still carry those specks.
#: 4: the sea is filled from the Natural Earth land polygons; the coastline pairing inverted
#:    every column south of a sea north of the theatre square (the Syria seam).
RECIPE = 4

#: What the base map is drawn from, published with the tiles so a pack says what it contains.
SOURCES: dict[str, dict] = {
    "natural_earth": {
        "name": ("Natural Earth 1:10 m coastlines, land polygons, rivers and places; "
                 "Mapzen terrain tiles"),
        "url": "https://www.naturalearthdata.com/about/terms-of-use/",
        "licence": "public-domain",
        "attribution": ("Natural Earth (public domain); relief from Mapzen/Amazon elevation tiles "
                        "(CC BY 4.0), derived from SRTM"),
    },
    "osm": {
        "name": "OpenStreetMap coastline, roads and places; Mapzen terrain tiles",
        "url": "https://www.openstreetmap.org/copyright",
        "licence": "ODbL-1.0",
        "attribution": ("© OpenStreetMap contributors (ODbL-1.0); relief from "
                        "Mapzen/Amazon elevation tiles (CC BY 4.0), derived from SRTM"),
    },
}


def square_side(span: float) -> int:
    """The smallest power-of-two tile extent that covers *span* metres."""
    value = 2 ** math.ceil(math.log2(span)) if span > 0 else 0
    return max(value, TILE_PX)


def grid_from_airbases(airbases: list[dict], leeway: float = DEFAULT_LEEWAY,
                       levels: list[int] | None = None) -> dict:
    """The covered square of a set of airfields: ``extent`` and the north-west ``origin``.

    The square is snapped outward to the grid of the DEEPEST level's tiles — the same alignment
    a hand-written manifest uses — so the origin lands on a tile corner and the airfields plus
    their leeway always fall inside the covered square.
    """
    if not airbases:
        raise ValueError("no airbases: a theatre cannot be placed without one")
    levels = list(levels if levels is not None else DEFAULT_LEVELS)
    south = min(float(base["x"]) for base in airbases) - leeway
    north = max(float(base["x"]) for base in airbases) + leeway
    west = min(float(base["z"]) for base in airbases) - leeway
    east = max(float(base["z"]) for base in airbases) + leeway
    extent = square_side(max(north - south, east - west))
    step = extent / 2 ** max(levels)
    origin = {
        "x": int(math.ceil(north / step) * step),
        "z": int(math.floor(west / step) * step),
    }
    if origin["x"] - extent > south or origin["z"] + extent < east:
        raise ValueError(f"span {north - south:.0f} x {east - west:.0f} m does not fit "
                         f"a {extent:g} m square at {2 ** max(levels)} tiles per side")
    return {
        "origin": origin,
        "extent": int(extent),
        "bounds": {
            "min_x": int(south),
            "max_x": int(north),
            "min_z": int(west),
            "max_z": int(east),
        },
    }


def canonical_name(theatre: str) -> str:
    """The theatre name a mission reports for *theatre*, resolved through the alias table.

    The manifest file is looked up by the mission's own ``map`` value (``SinaiMap``, not the
    folder's ``Sinai``), so the name written here has to be the canonical one.
    """
    if theatre in THEATRES:
        return theatre
    alias = THEATRE_ALIASES.get(str(theatre).strip().lower())
    if alias:
        return alias
    raise KeyError(f"unknown theatre {theatre!r}; known: {sorted(THEATRES)}")


def points_from_towns(theatre: str, towns: list[dict]) -> list[dict]:
    """Town positions projected into the theatre's own DCS metres.

    The second plain source, for a terrain whose ``beacons.lua`` is empty (Normandy, TheChannel,
    MarianasWWII ship none): the towns carry real coordinates, so they place the map the same way
    airfields do.
    """
    projection = projection_for(canonical_name(theatre)).as_dict()
    points = []
    for town in towns:
        x, z = tmerc_forward(float(town["lat"]), float(town["lon"]), projection)
        points.append({"name": town["name"], "x": x, "z": z, "beacons": 0})
    return points


def positions_digest(points: list[dict]) -> str:
    """A stable fingerprint of the positions a manifest was built from.

    Rounded to the metre and sorted, so the digest answers "did this terrain's airfield/town set
    change on disk" — a new airfield, a moved runway, a renamed town after a DCS update — and never
    a reordering or a file's mtime. Two installs of the same DCS version get the same digest; a beta
    install that added an airfield does not.
    """
    key = sorted((int(round(float(point["x"]))), int(round(float(point["z"]))))
                 for point in points)
    return "sha256:" + hashlib.sha256(json.dumps(key).encode("utf-8")).hexdigest()[:32]


def same_map(stored: dict | None, fresh: dict) -> bool:
    """Whether *stored* describes the same map as *fresh* — the test for a stale tile set."""
    if not stored:
        return False
    evidence = (stored.get("evidence") or {}).get("sha256")
    if evidence != (fresh.get("evidence") or {}).get("sha256"):
        return False
    # the RECIPE and the SOURCE are part of the answer: tiles cut by a different version of the
    # cutter, or from a different base map, are not this map's tiles even when the grid matches
    if stored.get("recipe") != fresh.get("recipe"):
        return False
    if (stored.get("source") or {}).get("key") != (fresh.get("source") or {}).get("key"):
        return False
    return all(stored.get(key) == fresh.get(key)
               for key in ("projection", "origin", "extent", "levels", "tile_px"))


#: Two place records closer than this are the same town under two spellings: Natural Earth carries
#: a settlement twice, once per source layer, and drawing both reads as a typo on the map.
SAME_PLACE_METRES = 10000.0


def named_places(towns: list[dict]) -> list[dict]:
    """*towns* with the duplicates removed: a city first, then its neighbours by distance.

    A map that prints "Nalchik" and "Naltchik" a few kilometres apart looks broken even though the
    data is only redundant. The kept record is the named city when there is one, and the first
    otherwise, so the result is stable for a given input order.
    """
    ordered = sorted(towns, key=lambda t: (not t.get("city"), str(t.get("name") or "")))
    kept: list[dict] = []
    for town in ordered:
        if not town.get("name"):
            continue
        x, z = float(town["x"]), float(town["z"])
        for other in kept:
            if math.hypot(x - float(other["x"]), z - float(other["z"])) < SAME_PLACE_METRES:
                break
        else:
            kept.append({"name": str(town["name"]), "x": round(x, 1), "z": round(z, 1),
                         "city": bool(town.get("city"))})
    return kept


def build_manifest(theatre: str, airbases: list[dict], *, leeway: float = DEFAULT_LEEWAY,
                   levels: list[int] | None = None, evidence: str = "beacons.lua",
                   source: str = "natural_earth") -> dict:
    """A manifest for *theatre* covering *airbases* plus *leeway*, valid for the reader."""
    canonical = canonical_name(theatre)
    projection = projection_for(canonical)
    levels = list(levels if levels is not None else DEFAULT_LEVELS)
    grid = grid_from_airbases(airbases, leeway, levels)
    manifest = {
        "theatre": canonical,
        "theatre_id": canonical,
        "title": canonical,
        "projection": projection.as_dict(),
        "axes": {"x": "north", "z": "east"},
        "bounds": grid["bounds"],
        "origin": grid["origin"],
        "extent": grid["extent"],
        "tile_px": TILE_PX,
        "levels": levels,
        "format": "png",
        "recipe": RECIPE,
        "evidence": {
            "source": evidence,
            "points": len(airbases),
            "sha256": positions_digest(airbases),
        },
        "source": {
            "key": source,
            **(SOURCES.get(source) or SOURCES["natural_earth"]),
            "built": time.strftime("%Y-%m-%d"),
            "tool": "services/radar/manifest.py",
            "layers": {"positions": f"{evidence}, {len(airbases)} points"},
        },
    }
    return validate_manifest(manifest)
