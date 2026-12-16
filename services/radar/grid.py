"""The theatre tile grid: manifest rules, the grid arithmetic and the on-disk manifest.

One manifest per theatre describes the projection, the theatre's DCS-metre bounds, the north-west
``origin``, the square ``extent`` every level covers and the contiguous zoom ``levels`` that were
baked. It is GENERATED: the bake derives it from the terrain's own airfield (or town) positions and
writes it next to the tiles it describes, never into the package. The projection constants it needs
live in :mod:`services.radar.projection`, one line per theatre — a map definition, not map data.

The tile grid is a fixed-zoom quadtree in DCS metres, never Web Mercator:

    level z:  2**z * 2**z tiles, each ``tile_px`` square
    tile (z, tx, ty) covers
        z in [origin.z + tx * size, origin.z + (tx + 1) * size)
        x in (origin.x - (ty + 1) * size, origin.x - ty * size]
    size = extent / 2**z

Row 0 is the northern edge, so the tiles are in the order a PNG shows them.

``validate_manifest`` is the single place the rules live: bounds inside the
covered square, levels contiguous from 0, licence and attribution present, and
a projection this package can actually evaluate.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Mapping

from services.radar.projection import ELLIPSOIDS, tmerc_forward

__all__ = [
    "MANIFEST_NAME",
    "ManifestError",
    "manifest_path",
    "read_manifest",
    "read_manifest_file",
    "write_manifest",
    "validate_manifest",
    "covered_bounds",
    "m_per_px",
    "tile_size",
    "tiles_per_side",
    "tile_bounds",
    "tile_xy",
    "valid_tile",
    "tile_path",
    "tile_count",
]

#: The manifest's name inside a theatre's tile directory.
MANIFEST_NAME = "manifest.json"

_REQUIRED = (
    "theatre",
    "theatre_id",
    "title",
    "projection",
    "axes",
    "bounds",
    "origin",
    "extent",
    "tile_px",
    "levels",
    "format",
    "source",
)

_REQUIRED_PROJECTION = ("proj", "lon_0", "x_0", "y_0", "k_0", "ellps")
_REQUIRED_SOURCE = ("name", "url", "licence", "attribution", "built", "tool")


class ManifestError(ValueError):
    """A theatre manifest that breaks one of the rules below."""


def _fail(message: str) -> None:
    raise ManifestError(message)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate_manifest(data: Mapping[str, Any]) -> dict:
    """Return ``data`` if it obeys every manifest rule, else raise ``ManifestError``."""
    if not isinstance(data, Mapping):
        _fail(f"manifest must be an object, got {type(data).__name__}")

    missing = [key for key in _REQUIRED if key not in data]
    if missing:
        _fail(f"missing keys: {missing}")

    # --- projection -----------------------------------------------------
    proj = data["projection"]
    if not isinstance(proj, Mapping):
        _fail("projection must be an object")
    missing = [key for key in _REQUIRED_PROJECTION if key not in proj]
    if missing:
        _fail(f"projection missing keys: {missing}")
    if proj["proj"] != "tmerc":
        _fail(f"projection.proj must be 'tmerc', got {proj['proj']!r}")
    if proj["ellps"] not in ELLIPSOIDS:
        _fail(f"projection.ellps {proj['ellps']!r} is not supported")
    if float(proj.get("lat_0", 0.0)) != 0.0:
        _fail("projection.lat_0 must be 0")
    if float(proj["k_0"]) != 0.9996:
        _fail(f"projection.k_0 must be 0.9996, got {proj['k_0']!r}")
    for key in ("lon_0", "x_0", "y_0", "k_0"):
        if not _is_number(proj[key]):
            _fail(f"projection.{key} must be a finite number")
    if proj.get("units", "m") != "m":
        _fail("projection.units must be 'm'")
    if proj.get("axis", "neu") != "neu":
        _fail("projection.axis must be 'neu'")

    # --- axes -----------------------------------------------------------
    axes = data["axes"]
    if axes != {"x": "north", "z": "east"}:
        _fail(f"axes must be {{'x': 'north', 'z': 'east'}}, got {axes!r}")

    # --- grid -----------------------------------------------------------
    if data["tile_px"] != 256:
        _fail(f"tile_px must be 256, got {data['tile_px']!r}")
    if data["format"] != "png":
        _fail(f"format must be 'png', got {data['format']!r}")

    extent = data["extent"]
    if not _is_number(extent) or extent <= 0:
        _fail(f"extent must be a positive number, got {extent!r}")
    if extent != int(extent) or int(math.log2(extent)) != math.log2(extent):
        _fail(f"extent must be a positive power of two, got {extent!r}")
    extent = int(extent)

    levels = data["levels"]
    if not isinstance(levels, list) or not levels:
        _fail("levels must be a non-empty list")
    if levels != list(range(len(levels))):
        _fail(f"levels must be contiguous from 0, got {levels!r}")

    origin = data["origin"]
    if not isinstance(origin, Mapping) or set(origin) != {"x", "z"}:
        _fail("origin must be an object with exactly 'x' and 'z'")
    if not _is_number(origin["x"]) or not _is_number(origin["z"]):
        _fail("origin.x and origin.z must be finite numbers")

    bounds = data["bounds"]
    if not isinstance(bounds, Mapping) or set(bounds) != {"min_x", "max_x", "min_z", "max_z"}:
        _fail("bounds must be an object with min_x/max_x/min_z/max_z")
    for key in bounds:
        if not _is_number(bounds[key]):
            _fail(f"bounds.{key} must be a finite number")
    if bounds["min_x"] >= bounds["max_x"]:
        _fail("bounds.min_x must be less than bounds.max_x")
    if bounds["min_z"] >= bounds["max_z"]:
        _fail("bounds.min_z must be less than bounds.max_z")

    cov = covered_bounds(data)
    if not (cov["min_x"] <= bounds["min_x"] and bounds["max_x"] <= cov["max_x"]):
        _fail(
            f"bounds x [{bounds['min_x']}, {bounds['max_x']}] fall outside the covered "
            f"square [{cov['min_x']}, {cov['max_x']}]"
        )
    if not (cov["min_z"] <= bounds["min_z"] and bounds["max_z"] <= cov["max_z"]):
        _fail(
            f"bounds z [{bounds['min_z']}, {bounds['max_z']}] fall outside the covered "
            f"square [{cov['min_z']}, {cov['max_z']}]"
        )

    # --- source ---------------------------------------------------------
    source = data["source"]
    if not isinstance(source, Mapping):
        _fail("source must be an object")
    missing = [key for key in _REQUIRED_SOURCE if key not in source]
    if missing:
        _fail(f"source missing keys: {missing}")
    for key in ("name", "url", "licence", "attribution", "built", "tool"):
        value = source[key]
        if not isinstance(value, str) or not value.strip():
            _fail(f"source.{key} must be a non-empty string")
    if "bytes" in source and (not isinstance(source["bytes"], int) or source["bytes"] < 0):
        _fail("source.bytes must be a non-negative integer")

    checksum = data.get("checksum")
    if checksum is not None:
        if not isinstance(checksum, str) or not checksum.startswith("sha256:"):
            _fail("checksum must be 'sha256:<hex>'")
        digest = checksum.split(":", 1)[1]
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            _fail("checksum digest must be 64 lowercase hex characters")

    return dict(data)


def manifest_path(root: Any, theatre: str) -> Path:
    """``<root>/<theatre>/manifest.json`` — the manifest of the tiles in that directory."""
    return Path(root) / str(theatre).lower() / MANIFEST_NAME


def read_manifest_file(path: Any) -> dict | None:
    """A manifest read from *path*, or ``None`` when the file is missing or unusable.

    A manifest that fails validation is treated as absent: the bake rebuilds it from the terrain,
    which is the only source that cannot go stale.
    """
    try:
        with Path(path).open("r", encoding="utf-8") as fh:
            return validate_manifest(json.load(fh))
    except (OSError, ValueError):
        return None


def read_manifest(root: Any, theatre: str) -> dict | None:
    """The stored manifest of *theatre* beside its tiles, or ``None``."""
    return read_manifest_file(manifest_path(root, theatre))


def write_manifest(root: Any, manifest: Mapping[str, Any]) -> Path:
    """Write *manifest* beside its tiles and return the path."""
    path = manifest_path(root, str(manifest["theatre_id"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(manifest), indent=2) + "\n", encoding="utf-8")
    return path


def covered_bounds(manifest: Mapping[str, Any]) -> dict:
    """The theatre square: the extent north-west of ``origin``."""
    origin = manifest["origin"]
    extent = manifest["extent"]
    return {
        "min_x": origin["x"] - extent,
        "max_x": origin["x"],
        "min_z": origin["z"],
        "max_z": origin["z"] + extent,
    }


def tiles_per_side(level: int) -> int:
    """Number of tiles along one side of a level."""
    return 2**level


def tile_size(manifest: Mapping[str, Any], level: int) -> float:
    """Metres covered by one tile edge at ``level``."""
    return manifest["extent"] / tiles_per_side(level)


def m_per_px(manifest: Mapping[str, Any], level: int) -> float:
    """Metres per pixel at ``level``."""
    return tile_size(manifest, level) / manifest["tile_px"]


def tile_bounds(manifest: Mapping[str, Any], level: int, tx: int, ty: int) -> dict:
    """The DCS-metre box ``(min_x, max_x, min_z, max_z)`` one tile covers."""
    size = tile_size(manifest, level)
    origin = manifest["origin"]
    min_z = origin["z"] + tx * size
    max_x = origin["x"] - ty * size
    return {"min_x": max_x - size, "max_x": max_x, "min_z": min_z, "max_z": min_z + size}


def tile_xy(manifest: Mapping[str, Any], x: float, z: float, level: int) -> tuple[int, int]:
    """Tile ``(tx, ty)`` that contains the DCS point ``(x, z)`` at ``level``.

    A point on a tile's northern or western edge belongs to that tile; a point on
    the southern or eastern edge of the whole square is clamped into the last
    tile so a point on a boundary always resolves.
    """
    size = tile_size(manifest, level)
    side = tiles_per_side(level)
    origin = manifest["origin"]
    tx = int(math.floor((z - origin["z"]) / size))
    ty = int(math.floor((origin["x"] - x) / size))
    return max(0, min(side - 1, tx)), max(0, min(side - 1, ty))


def valid_tile(manifest: Mapping[str, Any], level: int, tx: int, ty: int) -> bool:
    """True only for a level the manifest lists and an in-range tile index."""
    if not isinstance(level, int) or isinstance(level, bool):
        return False
    if level not in manifest["levels"]:
        return False
    if not isinstance(tx, int) or not isinstance(ty, int):
        return False
    if isinstance(tx, bool) or isinstance(ty, bool):
        return False
    side = tiles_per_side(level)
    return 0 <= tx < side and 0 <= ty < side


def tile_path(root: Path, manifest: Mapping[str, Any], level: int, tx: int, ty: int) -> Path:
    """``<root>/<theatre>/<level>/<tx>/<ty>.png`` — the layout the page serves."""
    theatre = str(manifest["theatre_id"]).lower()
    return Path(root) / theatre / str(level) / str(tx) / f"{ty}.{manifest['format']}"


def tile_count(manifest: Mapping[str, Any]) -> int:
    """Total tiles the manifest describes."""
    return sum(4**level for level in manifest["levels"])


def latlon_to_world(manifest: Mapping[str, Any], lat: float, lon: float) -> tuple[float, float]:
    """Project a WGS84 point with this manifest's own projection constants."""
    return tmerc_forward(lat, lon, manifest["projection"])
