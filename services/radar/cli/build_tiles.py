#!/usr/bin/env python3
"""Offline tile bake for one DCS theatre — the fixed-zoom quadtree of DESIGN.md §5.

Reads the theatre manifest (``<out>/manifest.json``, written by the bake from the terrain's own
airfields) for the projection, the DCS-metre bounds and the zoom levels, then renders those tiles
into ``<out>/<z>/<tx>/<ty>.png``.

Sources, all public and all cached under ``--cache`` so a re-run needs no network:

    land / water   Natural Earth land polygons, or OpenStreetMap coastline ways (ODbL-1.0)
    relief         Mapzen/Amazon terrain tiles (CC BY 4.0), terrarium encoding
    roads, rivers  OpenStreetMap highway / waterway ways (optional overlay)
    towns          OpenStreetMap place=city|town nodes
    airbases       the DCS install's Beacons.lua (optional; --airbases)

The bake never invents a layer: a source that could not be fetched is reported on
stdout and recorded in the manifest's ``source.layers`` as missing.

Usage
    python services/radar/cli/build_tiles.py                    # Caucasus, cached or fetched
    python services/radar/cli/build_tiles.py --airbases <Beacons.lua> --write-manifest
    python services/radar/cli/build_tiles.py --render out.png --levels 0 1 2
"""

from __future__ import annotations

import argparse
import hashlib
import io
import itertools
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from services.radar.grid import (  # noqa: E402
    MANIFEST_NAME,
    m_per_px,
    read_manifest_file,
    tiles_per_side,
)
from services.radar.manifest import named_places  # noqa: E402
from services.radar.projection import tmerc_forward, tmerc_inverse  # noqa: E402

# --- palette: the --scope-* tokens of mockups/radar/scope.css ------------------
SEA = (5, 8, 12)             # --scope-sea  #05080c
LAND_DARK = (13, 19, 26)     # between --scope-land #0f151d and --scope-void
LAND_LIGHT = (27, 38, 51)    # relief highlight, still inside the dark scheme
COAST = (47, 107, 125)       # --scope-coast #2f6b7d
RIVER = (22, 40, 51)         # --scope-grid inset, bluish
ROAD = (32, 44, 58)          # --scope-grid-2 #202c3a
VOID = (4, 7, 10)            # --scope-void, the pixel outside the theatre square

# --- sources ----------------------------------------------------------------
OVERPASS_ENDPOINTS = (
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.openstreetmap.ru/api/interpreter",
    "https://overpass-api.de/api/interpreter",
)
#: Rotates the endpoint a query starts at, so the parallel workers do not all queue on the first.
_ENDPOINT_TURN = itertools.count()
TERRARIUM = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
DEM_ZOOM = 9                 # ~250 m/px here: finer than the bake's deepest level
CELL_DEGREES = 2.0           # Overpass refuses large bboxes under load
USER_AGENT = "DCSServerBot-radar-bake/1.0 (+https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot)"

#: How many Overpass cells are asked for at once. The cost of a bake is the round-trip latency of
#: these public endpoints, not the drawing, so a few parallel requests turn hours into minutes. Kept
#: modest: these are shared, volunteer-run servers.
OVERPASS_WORKERS = 4
#: Terrain tiles are small and the host is a CDN; these tolerate more in flight.
DEM_WORKERS = 8

MASTER_LEVEL = 5             # the master raster is baked at level 5 (128 m/px here)


def log(message: str) -> None:
    print(message, flush=True)


# ---------------------------------------------------------------- OSM fetching


def _get(url: str, data: bytes | None = None, tries: int = 3) -> bytes:
    last: Exception | str = "no attempt"
    for attempt in range(tries):
        try:
            request = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=240) as response:
                return response.read()
        except Exception as exc:  # noqa: BLE001 - the next endpoint may answer
            last = exc
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{url}: {last}")


def overpass(query: str) -> dict:
    """One Overpass query, rotating the endpoints so parallel workers are spread across them."""
    body = urllib.parse.urlencode({"data": query}).encode()
    start = next(_ENDPOINT_TURN) % len(OVERPASS_ENDPOINTS)
    order = OVERPASS_ENDPOINTS[start:] + OVERPASS_ENDPOINTS[:start]
    last: Exception | str = "no endpoint answered"
    for endpoint in order + order:
        try:
            payload = _get(endpoint, body, tries=1)
            parsed = json.loads(payload)
            if "elements" in parsed:
                return parsed
            last = "response without elements"
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise RuntimeError(f"overpass: {last}")


def _cache_cells(bbox: dict, margin: float = 0.2) -> list[tuple[int, int, str]]:
    """Split a theatre's bounds into Overpass-sized lat/lon cells."""
    lat0, lat1, lon0, lon1 = _degree_window(bbox, margin)
    rows = max(1, math.ceil((lat1 - lat0) / CELL_DEGREES))
    cols = max(1, math.ceil((lon1 - lon0) / CELL_DEGREES))
    lat_edges = [lat0 + (lat1 - lat0) * k / rows for k in range(rows + 1)]
    lon_edges = [lon0 + (lon1 - lon0) * k / cols for k in range(cols + 1)]
    cells = []
    for i in range(rows):
        for j in range(cols):
            bb = (lat_edges[i], lon_edges[j], lat_edges[i + 1], lon_edges[j + 1])
            cells.append((i, j, "%g,%g,%g,%g" % bb))
    return cells


def _degree_window(bbox: dict, margin: float = 0.0,
                   projection: dict | None = None) -> tuple[float, float, float, float]:
    """The theatre's bounds as ``lat0, lat1, lon0, lon1`` degrees.

    ``projection`` lets a caller that is not the bake (the manifest refresher) use this without
    setting the module's own projection first.
    """
    proj = projection or _PROJ
    corners = [
        tmerc_inverse(bbox["min_x"], bbox["min_z"], proj),
        tmerc_inverse(bbox["min_x"], bbox["max_z"], proj),
        tmerc_inverse(bbox["max_x"], bbox["min_z"], proj),
        tmerc_inverse(bbox["max_x"], bbox["max_z"], proj),
    ]
    lats = [c[0] for c in corners]
    lons = [c[1] for c in corners]
    return (min(lats) - margin, max(lats) + margin, min(lons) - margin, max(lons) + margin)


# --- the open base: Natural Earth ------------------------------------------- #

#: Natural Earth 1:10 m, public domain. One download per file for the whole planet, used by every
#: theatre afterwards — no per-map queries, no rate limit, no attribution requirement.
NATURAL_EARTH = ("https://raw.githubusercontent.com/martynafford/natural-earth-geojson/"
                 "master/10m/{path}")

NE_FILES = {
    "coast": "physical/ne_10m_coastline.json",
    "land": "physical/ne_10m_land.json",
    "river": "physical/ne_10m_rivers_lake_centerlines.json",
    "town": "cultural/ne_10m_populated_places_simple.json",
}


def _ne_data(layer: str, cache: Path) -> dict:
    """The whole-planet GeoJSON for one layer, downloaded once and cached."""
    root = cache / "ne"
    root.mkdir(parents=True, exist_ok=True)
    path = root / Path(NE_FILES[layer]).name
    if not path.is_file() or path.stat().st_size < 1000:
        log(f"  {layer}: downloading {NE_FILES[layer]} (once for every theatre)")
        path.write_bytes(_get(NATURAL_EARTH.format(path=NE_FILES[layer]), tries=3))
        log(f"  {layer}: {path.stat().st_size / 1e6:.1f} MB cached")
    return json.loads(path.read_text(encoding="utf-8"))


def _ne_rings(data: dict) -> list[list]:
    """Every line and ring of a GeoJSON document, as lon/lat pairs."""
    rings = []
    for feature in data.get("features") or []:
        geometry = feature.get("geometry") or {}
        coordinates = geometry.get("coordinates") or []
        kind = geometry.get("type")
        if kind == "LineString":
            rings.append(coordinates)
        elif kind == "MultiLineString":
            rings.extend(coordinates)
        elif kind == "Polygon":
            rings.extend(coordinates)
        elif kind == "MultiPolygon":
            for polygon in coordinates:
                rings.extend(polygon)
    return rings


def fetch_ne_layer(name: str, layer: str, bbox: dict, cache: Path, enabled: bool = True,
                   margin: float = 0.2, projection: dict | None = None) -> dict:
    """One Natural Earth layer as Overpass-shaped elements, clipped to the theatre's window.

    The result is the same shape the OSM path returns (``way`` elements carrying ``geometry`` of
    ``lat``/``lon`` points), so the projection, the water mask and the renderer below are shared by
    both sources and neither can drift from the other.
    """
    if not enabled:
        return {"elements": [], "missing_cells": [], "disabled": True}
    data = _ne_data(layer, cache)
    lat0, lat1, lon0, lon1 = _degree_window(bbox, margin, projection)

    def inside(lat: float, lon: float) -> bool:
        return lat0 <= lat <= lat1 and lon0 <= lon <= lon1

    elements: list[dict] = []
    if layer == "town":
        for feature in data.get("features") or []:
            point = (feature.get("geometry") or {}).get("coordinates") or []
            if len(point) < 2:
                continue
            lon, lat = float(point[0]), float(point[1])
            if not inside(lat, lon):
                continue
            props = feature.get("properties") or {}
            population = int(props.get("pop_max") or 0)
            elements.append({"type": "node", "lat": lat, "lon": lon,
                             "tags": {"place": "city" if population >= 100000 else "town",
                                      "name": str(props.get("name") or props.get("NAME") or "").strip()}})
    else:
        for ring in _ne_rings(data):
            points = [(float(lon), float(lat)) for lon, lat in ring]
            if not any(inside(lat, lon) for lon, lat in points):
                continue
            elements.append({"type": "way",
                             "geometry": [{"lat": lat, "lon": lon} for lon, lat in points]})
    log(f"  {name}: {len(elements)} element(s) from Natural Earth")
    return {"elements": elements, "missing_cells": []}


def fetch_osm_layer(
    name: str, template: str, bbox: dict, cache: Path, enabled: bool = True,
    margin: float = 0.2,
) -> dict:
    """Fetch one Overpass layer cell by cell; each cell cached on its own.

    A cell's cache file is named by its own lat/lon box, never by its position in the grid: two
    theatres share a cache directory, and an index-named file would hand the second theatre the
    first one's coastline — silently, since the data looks perfectly valid.

    A cell that never answers is left out and counted as missing, so a partial
    source is reported rather than quietly replaced by an empty one.
    """
    root = cache / "osm" / name
    root.mkdir(parents=True, exist_ok=True)
    if not enabled:
        return {"elements": [], "missing_cells": [], "disabled": True}

    def fetch_cell(bb: str, path: Path) -> tuple[str, list | None]:
        try:
            data = overpass(template.format(bb=bb))
        except Exception as exc:  # noqa: BLE001
            log(f"  {name}: cell {bb} not reachable ({str(exc)[:90]})")
            return bb, None
        path.write_text(json.dumps(data), encoding="utf-8")
        log(f"  {name}: cell {bb} -> {len(data['elements'])} elements")
        return bb, data["elements"]

    elements: list = []
    missing: list = []
    pending: list[tuple[str, Path]] = []
    for _i, _j, bb in _cache_cells(bbox, margin):
        path = root / (hashlib.sha1(bb.encode("utf-8")).hexdigest()[:16] + ".json")
        if path.is_file() and path.stat().st_size > 50:
            elements.extend(json.loads(path.read_text(encoding="utf-8"))["elements"])
        else:
            pending.append((bb, path))
    if pending:
        log(f"  {name}: {len(pending)} cell(s) to fetch, {OVERPASS_WORKERS} at a time")
        with ThreadPoolExecutor(max_workers=OVERPASS_WORKERS) as pool:
            for bb, got in pool.map(lambda item: fetch_cell(*item), pending):
                if got is None:
                    missing.append(bb)
                else:
                    elements.extend(got)
    return {"elements": elements, "missing_cells": missing}


# --- land / water ------------------------------------------------------------


def coastline_segments(ways: list[list]) -> np.ndarray:
    """Every coastline edge as an ``(x1, z1, x2, z2)`` row in DCS metres."""
    rows = []
    for way in ways:
        for (x1, z1), (x2, z2) in zip(way, way[1:]):
            if x1 != x2 or z1 != z2:
                rows.append((x1, z1, x2, z2))
    return np.asarray(rows, dtype=np.float64).reshape(-1, 4)


def water_from_land(land: dict, manifest: dict, size: int, margin: float = 0.2) -> np.ndarray:
    """Boolean water mask of the theatre square: the inverse of the Natural Earth land polygons.

    Every polygon is filled as land, its interior rings as water, in the theatre's own
    projection. The coastline layer is a set of open line fragments, and pairing its crossings
    from a fixed north anchor inverts every column south of a sea that lies north of the square
    (the Black Sea above the Syria theatre); a filled polygon needs no anchor.
    """
    lat0, lat1, lon0, lon1 = _degree_window(manifest["bounds"], margin, manifest["projection"])
    origin = manifest["origin"]
    scale = size / manifest["extent"]
    canvas = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(canvas)
    for feature in land.get("features") or []:
        geometry = feature.get("geometry") or {}
        kind = geometry.get("type")
        polygons = ([geometry.get("coordinates") or []] if kind == "Polygon"
                    else (geometry.get("coordinates") or []) if kind == "MultiPolygon" else [])
        for polygon in polygons:
            if not polygon:
                continue
            exterior = [(float(lon), float(lat)) for lon, lat in polygon[0]]
            if not any(lat0 <= lat <= lat1 and lon0 <= lon <= lon1 for lon, lat in exterior):
                continue
            for index, ring in enumerate(polygon):
                points = []
                for lon, lat in ring:
                    x, z = tmerc_forward(float(lat), float(lon), manifest["projection"])
                    points.append(((z - origin["z"]) * scale, (origin["x"] - x) * scale))
                if len(points) >= 3:
                    draw.polygon(points, fill=255 if index == 0 else 0)
    return np.asarray(canvas) == 0


def ne_land_mask(manifest: dict, cache: Path, size: int, margin: float = 0.2) -> np.ndarray:
    """The sea mask of a theatre from the Natural Earth land polygons (cached once per install)."""
    return water_from_land(_ne_data("land", cache), manifest, size, margin)


def water_mask(segments: np.ndarray, manifest: dict, size: int) -> np.ndarray:
    """Boolean water mask from OSM coastline ways by ray parity: a point is water when a ray
    straight north crosses the coastline an odd number of times.

    The fetched ways are cut to the theatre's cells, so the northernmost crossing in a column is
    the cut at the window edge and the count is taken against land. Natural Earth's coastline is
    NOT cut (whole fragments are kept) and this pairing is wrong for it — see ``water_from_land``.
    """
    origin = manifest["origin"]
    scale = size / manifest["extent"]
    z1 = (segments[:, 1] - origin["z"]) * scale
    z2 = (segments[:, 3] - origin["z"]) * scale
    x1 = (origin["x"] - segments[:, 0]) * scale
    x2 = (origin["x"] - segments[:, 2]) * scale

    mask = np.zeros((size, size), dtype=bool)
    keep = z1 != z2
    z1, z2, x1, x2 = z1[keep], z2[keep], x1[keep], x2[keep]
    lo = np.minimum(z1, z2)
    hi = np.maximum(z1, z2)

    # bucket every edge into the columns it spans
    buckets: dict[int, list[int]] = {}
    for index in range(len(z1)):
        first = max(0, int(math.ceil(lo[index] - 0.5)))
        last = min(size - 1, int(math.floor(hi[index] - 0.5)))
        for column in range(first, last + 1):
            buckets.setdefault(column, []).append(index)

    for column, indices in buckets.items():
        centre = column + 0.5
        idx = np.asarray(indices)
        t = (centre - z1[idx]) / (z2[idx] - z1[idx])
        rows = np.sort(x1[idx] + t * (x2[idx] - x1[idx]))
        for k in range(0, len(rows) - 1, 2):
            top = max(0, int(round(rows[k])))
            bottom = min(size, int(round(rows[k + 1])))
            if bottom > top:
                mask[top:bottom, column] = True
    return mask


# --- DEM ------------------------------------------------------------------


def _lonlat_to_dem_pixel(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    n = 2**zoom
    x = (lon + 180.0) / 360.0 * n
    sin_lat = math.sin(math.radians(lat))
    y = (0.5 - math.log((1 + sin_lat) / (1 - sin_lat)) / (4 * math.pi)) * n
    return x * 256.0, y * 256.0


def fetch_dem(bbox: dict, cache: Path, zoom: int = DEM_ZOOM) -> tuple[np.ndarray, dict]:
    """Terrarium elevation mosaic covering ``bbox``; returns ``(array, geo_box)``."""
    corners = [
        tmerc_inverse(bbox["min_x"], bbox["min_z"], _PROJ),
        tmerc_inverse(bbox["min_x"], bbox["max_z"], _PROJ),
        tmerc_inverse(bbox["max_x"], bbox["min_z"], _PROJ),
        tmerc_inverse(bbox["max_x"], bbox["max_z"], _PROJ),
    ]
    lat0 = min(c[0] for c in corners) - 0.05
    lat1 = max(c[0] for c in corners) + 0.05
    lon0 = min(c[1] for c in corners) - 0.05
    lon1 = max(c[1] for c in corners) + 0.05

    px0, py0 = _lonlat_to_dem_pixel(lat1, lon0, zoom)
    px1, py1 = _lonlat_to_dem_pixel(lat0, lon1, zoom)
    tx0, ty0 = int(px0 // 256), int(py0 // 256)
    tx1, ty1 = int(px1 // 256), int(py1 // 256)

    width = (tx1 - tx0 + 1) * 256
    height = (ty1 - ty0 + 1) * 256
    mosaic = np.zeros((height, width), dtype=np.float32)
    root = cache / "dem" / str(zoom)
    root.mkdir(parents=True, exist_ok=True)

    def fetch_tile(tx: int, ty: int) -> str:
        path = root / str(tx) / f"{ty}.png"
        if path.is_file() and path.stat().st_size >= 100:
            return "cached"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.write_bytes(_get(TERRARIUM.format(z=zoom, x=tx, y=ty), tries=2))
            return "fetched"
        except Exception:  # noqa: BLE001 - a hole in the coverage is reported
            return "missing"

    wanted = [(tx, ty) for ty in range(ty0, ty1 + 1) for tx in range(tx0, tx1 + 1)]
    with ThreadPoolExecutor(max_workers=DEM_WORKERS) as pool:
        outcomes = list(pool.map(lambda pair: fetch_tile(*pair), wanted))
    fetched = outcomes.count("fetched")
    missing = outcomes.count("missing")

    for ty in range(ty0, ty1 + 1):
        for tx in range(tx0, tx1 + 1):
            path = root / str(tx) / f"{ty}.png"
            try:
                tile = np.asarray(Image.open(io.BytesIO(path.read_bytes())).convert("RGB"),
                                  dtype=np.float32)
            except (OSError, ValueError):  # the hole fetch_tile counted
                continue
            elevation = tile[..., 0] * 256.0 + tile[..., 1] + tile[..., 2] / 256.0 - 32768.0
            row = (ty - ty0) * 256
            col = (tx - tx0) * 256
            mosaic[row:row + 256, col:col + 256] = elevation
    log(f"  relief: {fetched} tiles fetched, {missing} missing, mosaic {width}x{height}")
    geo = {
        "lat0": lat1, "lat1": lat0, "lon0": lon0, "lon1": lon1,
        "px0": tx0 * 256, "py0": ty0 * 256, "px1": (tx1 + 1) * 256, "py1": (ty1 + 1) * 256,
        "zoom": zoom, "missing": missing,
    }
    return mosaic, geo


def _dem_pixel(lat: float, lon: float, geo: dict) -> tuple[float, float]:
    px, py = _lonlat_to_dem_pixel(lat, lon, geo["zoom"])
    return px - geo["px0"], py - geo["py0"]


def hillshade(lat: float, lon: float, geo: dict, mosaic: np.ndarray) -> float:
    """0..1 shading from the elevation gradient, sun at 315 deg / 45 deg."""
    px, py = _dem_pixel(lat, lon, geo)
    iy, ix = int(py), int(px)
    if not (1 <= iy < mosaic.shape[0] - 1 and 1 <= ix < mosaic.shape[1] - 1):
        return 0.5
    dz_dx = (mosaic[iy, ix + 1] - mosaic[iy, ix - 1]) / 2.0
    dz_dy = (mosaic[iy + 1, ix] - mosaic[iy - 1, ix]) / 2.0
    # metres per DEM pixel in this projection
    step = 156543.03392 * math.cos(math.radians(lat)) / 2**geo["zoom"]
    slope = math.atan(math.hypot(dz_dx, dz_dy) / step)
    aspect = math.atan2(dz_dy, -dz_dx)
    sun_az, sun_alt = math.radians(315.0), math.radians(45.0)
    shade = math.sin(sun_alt) * math.cos(slope) + math.cos(sun_alt) * math.sin(slope) * math.cos(sun_az - aspect)
    return max(0.0, min(1.0, shade))


# --- Beacons.lua ------------------------------------------------------------

# ``parse_beacons`` lives in the package (``services.radar.beacons``) because the service
# itself places a theatre from the same file.
from services.radar.beacons import parse_beacons  # noqa: E402,F401


# --- rendering --------------------------------------------------------------


def build_master(manifest: dict, sources: dict) -> Image.Image:
    """One square RGB raster of the theatre at ``MASTER_LEVEL`` resolution."""
    extent = manifest["extent"]
    origin = manifest["origin"]
    level = MASTER_LEVEL
    px_per_side = manifest["tile_px"] * tiles_per_side(level)
    mpp = m_per_px(manifest, level)

    log(f"  master {px_per_side}x{px_per_side} px, {mpp:.0f} m/px")

    # land/water comes from the coastline parity mask
    water = sources["water"]

    # relief: hillshade sampled on a coarse grid, upsampled to the master
    mosaic, geo = sources["dem"]
    grid = 512
    step = px_per_side / grid
    shade = np.zeros((grid, grid), dtype=np.float32)
    for gy in range(grid):
        x = origin["x"] - (gy + 0.5) * step * mpp
        for gx in range(grid):
            z = origin["z"] + (gx + 0.5) * step * mpp
            lat, lon = tmerc_inverse(x, z, manifest["projection"])
            shade[gy, gx] = hillshade(lat, lon, geo, mosaic)
    shade_img = Image.fromarray((shade * 255).astype(np.uint8), mode="L").resize(
        (px_per_side, px_per_side), Image.BILINEAR
    )
    shade_full = np.asarray(shade_img, dtype=np.float32) / 255.0

    # colour: flat sea, shaded land; done in row blocks to bound memory
    rgb = np.empty((px_per_side, px_per_side, 3), dtype=np.uint8)
    rgb[:] = np.array(SEA, dtype=np.uint8)
    dark = np.array(LAND_DARK, dtype=np.float32)
    light = np.array(LAND_LIGHT, dtype=np.float32)
    delta = light - dark
    for top in range(0, px_per_side, 1024):
        block = slice(top, min(px_per_side, top + 1024))
        tint = dark + delta * shade_full[block][..., None]
        rows = ~water[block]
        target = rgb[block]
        target[rows] = tint[rows].clip(0, 255).astype(np.uint8)
        rgb[block] = target

    # coast: the band where the water mask meets land
    edge = np.zeros_like(water)
    edge[1:, :] |= water[1:, :] ^ water[:-1, :]
    edge[:, 1:] |= water[:, 1:] ^ water[:, :-1]
    thick = edge.copy()
    for axis in (0, 1):
        for offset in (1, -1):
            thick |= np.roll(edge, offset, axis=axis)
    rgb[thick] = np.array(COAST, dtype=np.uint8)

    return Image.fromarray(rgb.clip(0, 255).astype(np.uint8), mode="RGB")


def draw_overlay(manifest: dict, image: Image.Image, overlay: dict, airbases: list, level: int) -> None:
    """Draw roads, rivers, towns and airbase markers on one level's full canvas."""
    origin = manifest["origin"]
    scale = image.size[0] / manifest["extent"]

    def to_px(x, z):
        return ((z - origin["z"]) * scale, (origin["x"] - x) * scale)

    draw = ImageDraw.Draw(image)
    # the coastline is redrawn at every level: the master's 3-px band is a quarter
    # of a pixel by level 2 and would vanish under the resample
    width = 1 if level <= 2 else 2
    for way in overlay.get("coast", []):
        draw.line([to_px(x, z) for x, z in way], fill=COAST, width=width)
    # below level 3 a one-pixel road is kilometres wide on screen: the overlay is
    # a zoomed-in detail, not a nation-wide spider web
    if level >= 3:
        for way in overlay.get("rivers", []):
            draw.line([to_px(x, z) for x, z in way], fill=RIVER, width=width)
        for way in overlay.get("roads", []):
            draw.line([to_px(x, z) for x, z in way], fill=ROAD, width=width)
    # towns and airfields are NOT drawn here: a marker baked into the picture is the size of a
    # pixel at one zoom and a speck at every other. The page draws them, at screen size, from the
    # manifest — so both stay legible from the whole-theatre view down to the runway.


def level_canvas(manifest: dict, master: Image.Image, overlay: dict, airbases: list, level: int) -> Image.Image:
    """The whole theatre at one level: the master resampled, then the vectors redrawn.

    Redrawing instead of shrinking a picture is what keeps the coastline one clean pixel
    wide at every zoom; a 1-px line in an 8192-px master is four times thinner than a pixel
    by level 3.
    """
    side = manifest["tile_px"] * tiles_per_side(level)
    if side == master.size[0]:
        image = master.copy()
    else:
        image = master.resize((side, side), Image.LANCZOS)
    draw_overlay(manifest, image, overlay, airbases, level)
    return image


def cut_tiles(manifest: dict, master: Image.Image, overlay: dict, airbases: list,
              out_dir: Path, levels: list[int]) -> dict:
    """Cut every level's tiles out of that level's canvas; returns byte totals."""
    stats: dict[int, dict] = {}
    digest = hashlib.sha256()
    deepest = max(manifest["levels"])
    for level in manifest["levels"]:
        if levels and level not in levels:
            continue
        side_tiles = tiles_per_side(level)
        if level > MASTER_LEVEL:
            canvas = level_canvas(manifest, master, overlay, airbases, MASTER_LEVEL)
        else:
            canvas = level_canvas(manifest, master, overlay, airbases, level)
        crop_px = canvas.size[0] / side_tiles
        total = 0
        for ty in range(side_tiles):
            for tx in range(side_tiles):
                left, top = tx * crop_px, ty * crop_px
                box = (int(round(left)), int(round(top)), int(round(left + crop_px)), int(round(top + crop_px)))
                tile = canvas.crop(box)
                if tile.size != (manifest["tile_px"], manifest["tile_px"]):
                    tile = tile.resize((manifest["tile_px"], manifest["tile_px"]), Image.LANCZOS)
                path = out_dir / str(level) / str(tx) / f"{ty}.png"
                path.parent.mkdir(parents=True, exist_ok=True)
                tile.save(path, format="PNG", optimize=True)
                payload = path.read_bytes()
                digest.update(path.name.encode())
                digest.update(payload)
                total += len(payload)
        stats[level] = {"tiles": side_tiles * side_tiles, "bytes": total}
        log(f"  level {level}: {side_tiles * side_tiles} tiles, {total / 1e6:.2f} MB")
        del canvas
    return {"levels": stats, "bytes": sum(s["bytes"] for s in stats.values()), "sha256": digest.hexdigest()}


# --- main -------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="bake one theatre's radar tiles")
    parser.add_argument("--theatre", default="Caucasus")
    parser.add_argument("--out", type=Path, default=None,
                        help="tile directory of the theatre (default <repo>/radar/<theatre>)")
    parser.add_argument("--manifest", type=Path, default=None,
                        help="manifest to render (default <out>/manifest.json)")
    parser.add_argument("--cache", type=Path, default=REPO / ".cache" / "radar")
    parser.add_argument("--source", default="natural_earth", choices=("natural_earth", "osm"),
                        help="where the base comes from: Natural Earth (one 60 MB download, "
                             "public domain, minutes) or OSM/Overpass (per-cell queries, hours)")
    parser.add_argument("--levels", type=int, nargs="*", default=None)
    parser.add_argument("--airbases", type=Path, default=None, help="path to a terrain's Beacons.lua")
    parser.add_argument("--no-roads", action="store_true")
    parser.add_argument("--no-rivers", action="store_true")
    parser.add_argument("--render", type=Path, default=None, help="write a mosaic PNG of --render-level")
    parser.add_argument("--render-level", type=int, default=3)
    parser.add_argument("--write-manifest", action="store_true")
    args = parser.parse_args(argv)

    global _PROJ
    out_dir = args.out or (REPO / "radar" / str(args.theatre).lower())
    manifest_file = args.manifest or (out_dir / MANIFEST_NAME)
    manifest = read_manifest_file(manifest_file)
    if manifest is None:
        log(f"no usable manifest at {manifest_file} - run make_manifest.py --write, or let the "
            f"bot's bake write it on start.")
        return 2
    _PROJ = manifest["projection"]
    cache = args.cache
    cache.mkdir(parents=True, exist_ok=True)

    log(f"bake {manifest['theatre']}: bounds {manifest['bounds']}, levels {manifest['levels']}")

    log("sources:")
    # the coastline is fetched wider than the theatre: a coastline cut by the
    # fetch window would leave the water/land parity with a gap
    if args.source == "natural_earth":
        coast = fetch_ne_layer("coast", "coast", manifest["bounds"], cache, margin=1.5)
        towns = fetch_ne_layer("town", "town", manifest["bounds"], cache)
        rivers = fetch_ne_layer("river", "river", manifest["bounds"], cache,
                                enabled=not args.no_rivers)
        roads = {"elements": [], "missing_cells": []}
        log("  roads: not in this source (Natural Earth carries none)")
    else:
        coast = fetch_osm_layer(
            "coast", '[out:json][timeout:300];way["natural"="coastline"]({bb});out geom;',
            manifest["bounds"], cache, margin=1.5,
        )
        towns = fetch_osm_layer(
            "town", '[out:json][timeout:120];node["place"~"^(city|town)$"]({bb});out body;',
            manifest["bounds"], cache,
        )
        roads = fetch_osm_layer(
            "road", '[out:json][timeout:180];way["highway"~"^(motorway|trunk|primary)$"]({bb});out geom;',
            manifest["bounds"], cache, enabled=not args.no_roads,
        )
        rivers = fetch_osm_layer(
            "river", '[out:json][timeout:180];way["waterway"="river"]({bb});out geom;',
            manifest["bounds"], cache, enabled=not args.no_rivers,
        )

    ways = [
        [tmerc_forward(g["lat"], g["lon"], manifest["projection"]) for g in e["geometry"]]
        for e in coast["elements"]
        if e.get("type") == "way" and e.get("geometry")
    ]
    segments = coastline_segments(ways)
    log(f"  coastline: {len(ways)} ways, {len(segments)} edges")

    def ways_to_dcs(elements):
        out = []
        for element in elements:
            geometry = element.get("geometry")
            if not geometry:
                continue
            out.append([tmerc_forward(g["lat"], g["lon"], manifest["projection"]) for g in geometry])
        return out

    overlay = {
        "coast": ways,
        "roads": ways_to_dcs(roads["elements"]),
        "rivers": ways_to_dcs(rivers["elements"]),
        "towns": [
            {
                "x": tmerc_forward(e["lat"], e["lon"], manifest["projection"])[0],
                "z": tmerc_forward(e["lat"], e["lon"], manifest["projection"])[1],
                "city": e.get("tags", {}).get("place") == "city",
                "name": e.get("tags", {}).get("name", ""),
            }
            for e in towns["elements"]
            if e.get("type") == "node" and "lat" in e
        ],
    }

    airbases = []
    if args.airbases:
        airbases = parse_beacons(args.airbases)
        log(f"  airbases: {len(airbases)} airfields from {args.airbases}")

    # The named points go into the manifest, not into the picture: a dot baked into a tile cannot
    # carry a name, and a marker baked at one zoom is a speck at every other. The page draws both
    # at screen size from here.
    manifest["airbases"] = [{"name": str(a["name"]), "x": round(float(a["x"]), 1),
                             "z": round(float(a["z"]), 1)} for a in airbases]
    manifest["towns"] = named_places(overlay["towns"])
    try:
        # beside THIS tile directory, whatever it is called: the reader looks for the manifest next
        # to the tiles it serves
        (out_dir / MANIFEST_NAME).write_text(json.dumps(dict(manifest), indent=2) + "\n",
                                             encoding="utf-8")
        log(f"  manifest: {len(manifest['airbases'])} airfields, {len(manifest['towns'])} places")
    except OSError as exc:
        log(f"  manifest not written ({exc}) - no airfields and no place names will be drawn")

    mosaic, geo = fetch_dem(manifest["bounds"], cache)
    master_px = manifest["tile_px"] * tiles_per_side(MASTER_LEVEL)
    if args.source == "natural_earth":
        water = ne_land_mask(manifest, cache, master_px)
    else:
        water = water_mask(segments, manifest, master_px)
    log(f"  water: {water.mean() * 100:.1f}% of the master is sea")
    sources = {"water": water, "dem": (mosaic, geo)}

    master = build_master(manifest, sources)
    result = cut_tiles(manifest, master, overlay, airbases, out_dir, args.levels or [])

    missing = {
        "coastline": coast["missing_cells"],
        "towns": towns["missing_cells"],
        "roads": roads["missing_cells"],
        "rivers": rivers["missing_cells"],
    }
    report = {
        "theatre": manifest["theatre"],
        "master_px": master.size[0],
        "m_per_px": m_per_px(manifest, MASTER_LEVEL),
        "levels": {str(k): v for k, v in result["levels"].items()},
        "bytes": result["bytes"],
        "sha256": result["sha256"],
        "counts": {
            "coast_ways": len(ways),
            "coast_edges": int(len(segments)),
            "sea_fraction": round(float(water.mean()), 4),
            "towns": len(overlay["towns"]),
            "roads": len(overlay["roads"]),
            "rivers": len(overlay["rivers"]),
            "airbases": len(airbases),
        },
        "missing_cells": {k: v for k, v in missing.items() if v},
        "dem_missing_tiles": geo["missing"],
        "out": str(out_dir),
    }
    (cache / f"{manifest['theatre_id'].lower()}-build.json").write_text(json.dumps(report, indent=2))
    log(json.dumps(report, indent=2))

    if args.render:
        args.render.parent.mkdir(parents=True, exist_ok=True)
        level = args.render_level
        side = tiles_per_side(level)
        canvas = Image.new("RGB", (side * manifest["tile_px"],) * 2, VOID)
        for ty in range(side):
            for tx in range(side):
                path = out_dir / str(level) / str(tx) / f"{ty}.png"
                if path.is_file():
                    canvas.paste(Image.open(path).convert("RGB"), (tx * manifest["tile_px"], ty * manifest["tile_px"]))
        canvas.save(args.render)
        log(f"  render level {level} -> {args.render}")

    if args.write_manifest:
        path = manifest_file
        data = json.loads(path.read_text(encoding="utf-8"))
        data["source"]["bytes"] = result["bytes"]
        data["source"]["built"] = time.strftime("%Y-%m-%d")
        data["checksum"] = "sha256:" + result["sha256"]
        data["source"]["layers"] = {
            "coastline": "OpenStreetMap natural=coastline ways" if not missing["coastline"] else "partial",
            "relief": "Mapzen/Amazon terrarium tiles" if not geo["missing"] else "partial",
            "roads": "absent" if args.no_roads else ("OpenStreetMap highway=motorway|trunk|primary" if not missing["roads"] else "partial"),
            "rivers": "absent" if args.no_rivers else ("OpenStreetMap waterway=river" if not missing["rivers"] else "partial"),
            "towns": "OpenStreetMap place=city|town" if not missing["towns"] else "partial",
            "airbases": f"Beacons.lua, {len(airbases)} airfields" if airbases else "absent",
        }
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        log(f"  manifest updated: {path}")
    return 0


_PROJ: Any = None

if __name__ == "__main__":
    raise SystemExit(main())
