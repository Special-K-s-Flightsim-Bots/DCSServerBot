"""DCS World theatre projection: Transverse Mercator on WGS84, expressed in DCS axes.

Every DCS theatre is a Transverse Mercator plane on WGS84 with ``lat_0 = 0``,
``k_0 = 0.9996`` and one false origin per map. The plane axes are the game's:

    x  northing (metres, north positive)
    z  easting  (metres, east positive)
    y  altitude (not handled here)

``tmerc_forward`` maps ``(lat, lon)`` in decimal degrees to ``(x, z)`` and
``tmerc_inverse`` maps ``(x, z)`` back to ``(lat, lon)``. Both are pure: no I/O,
no globals mutated, no clock.

The forward and inverse series are Snyder's (*Map Projections: A Working Manual*,
eq. 8-9/8-10 and 8-17..8-25) truncated at A**6 / D**6, i.e. sub-millimetre
inside 3 degrees of the central meridian and sub-centimetre at 10 degrees, which
covers every theatre edge in the table below.

Reference vectors (see ``tests/test_radar_projection.py``):

    Caucasus   42.5172 N  41.8622 E  ->  x -252691.2343  z  628703.2537
    PersianGulf 24.4234079 N 54.6547207 E -> x -191814.92  z -162041.94
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping

__all__ = [
    "Projection",
    "THEATRES",
    "THEATRE_ALIASES",
    "projection_for",
    "tmerc_forward",
    "tmerc_inverse",
]


@dataclass(frozen=True)
class Projection:
    """One theatre's transverse Mercator constants, in degrees and metres."""

    lon_0: float
    x_0: float
    y_0: float
    k_0: float = 0.9996
    ellps: str = "WGS84"

    def as_dict(self) -> dict:
        """The manifest form of this projection."""
        return {
            "proj": "tmerc",
            "lat_0": 0.0,
            "lon_0": self.lon_0,
            "k_0": self.k_0,
            "x_0": self.x_0,
            "y_0": self.y_0,
            "ellps": self.ellps,
            "axis": "neu",
            "units": "m",
        }


# Ellipsoid name -> (semi-major axis in metres, inverse flattening). Every DCS
# theatre uses WGS84; the table exists so a non-WGS84 manifest is refused rather
# than silently projected with the wrong figure.
ELLIPSOIDS: dict[str, tuple[float, float]] = {
    "WGS84": (6378137.0, 298.257223563),
}

# Theatre name -> constants. Names are the values of ``env.mission.theatre``.
THEATRES: dict[str, Projection] = {
    "Afghanistan": Projection(lon_0=63.0, x_0=-300150.000003, y_0=-3759657.000001),
    "Caucasus": Projection(
        lon_0=33.0,
        x_0=-99516.99999766012,
        y_0=-4998115.000001914,
    ),
    "Falklands": Projection(lon_0=-57.0, x_0=147640.0, y_0=5815417.0),
    "GermanyCW": Projection(lon_0=21.0, x_0=35427.620001, y_0=-6061633.128002),
    "Iraq": Projection(lon_0=45.0, x_0=72290.000001, y_0=-3680056.999998),
    "Kola": Projection(lon_0=21.0, x_0=-62701.999999, y_0=-7543625.000001),
    "MarianaIslands": Projection(lon_0=147.0, x_0=238418.0, y_0=-1491839.999999),
    "MarianaIslandsWWII": Projection(lon_0=147.0, x_0=238418.0, y_0=-1491839.999999),
    "Nevada": Projection(lon_0=-117.0, x_0=-193996.81, y_0=-4410028.064),
    "Normandy": Projection(lon_0=-3.0, x_0=-195525.999998, y_0=-5484812.999999),
    "PersianGulf": Projection(lon_0=57.0, x_0=75755.999999, y_0=-2894933.0),
    "SinaiMap": Projection(lon_0=33.0, x_0=169222.0, y_0=-3325312.999999),
    "Syria": Projection(lon_0=39.0, x_0=282801.0, y_0=-3879866.000001),
    "TheChannel": Projection(lon_0=3.0, x_0=99376.0, y_0=-5636889.0),
}

# Lower-case spellings that appear in mission files and terrain directory names.
THEATRE_ALIASES: dict[str, str] = {
    "caucasus": "Caucasus",
    "afghanistan": "Afghanistan",
    "falklands": "Falklands",
    "germanycw": "GermanyCW",
    "germanycoldwar": "GermanyCW",
    "iraq": "Iraq",
    "kola": "Kola",
    "marianaislands": "MarianaIslands",
    "marianaswwii": "MarianaIslandsWWII",
    "marianaislandswwii": "MarianaIslandsWWII",
    "nevada": "Nevada",
    "normandy": "Normandy",
    "persiangulf": "PersianGulf",
    "sinaimap": "SinaiMap",
    "sinai": "SinaiMap",
    "syria": "Syria",
    "thechannel": "TheChannel",
}


def projection_for(theatre: str) -> Projection:
    """Constants for a theatre name, case-insensitively. ``KeyError`` if unknown."""
    if theatre in THEATRES:
        return THEATRES[theatre]
    key = theatre.strip().lower()
    if key in THEATRE_ALIASES:
        return THEATRES[THEATRE_ALIASES[key]]
    raise KeyError(f"unknown theatre {theatre!r}; known: {sorted(THEATRES)}")


def _as_projection(proj: Projection | Mapping) -> Projection:
    """Coerce a manifest projection block into a ``Projection``."""
    if isinstance(proj, Projection):
        return proj
    if not isinstance(proj, Mapping):
        raise TypeError(f"projection must be Projection or mapping, got {type(proj)!r}")
    scheme = proj.get("proj", "tmerc")
    if scheme != "tmerc":
        raise ValueError(f"unsupported projection scheme {scheme!r}")
    lat_0 = float(proj.get("lat_0", 0.0))
    if lat_0 != 0.0:
        raise ValueError("transverse Mercator with lat_0 != 0 is not modelled")
    if proj.get("axis", "neu") != "neu":
        raise ValueError(f"unsupported axis order {proj.get('axis')!r}")
    if proj.get("units", "m") != "m":
        raise ValueError(f"unsupported units {proj.get('units')!r}")
    ellps = str(proj.get("ellps", "WGS84"))
    if ellps not in ELLIPSOIDS:
        raise ValueError(f"unsupported ellipsoid {ellps!r}")
    return Projection(
        lon_0=float(proj["lon_0"]),
        x_0=float(proj["x_0"]),
        y_0=float(proj["y_0"]),
        k_0=float(proj.get("k_0", 0.9996)),
        ellps=ellps,
    )


def _figure(ellps: str) -> tuple[float, float, float]:
    """(a, e2, ep2) for an ellipsoid name."""
    a, inv_f = ELLIPSOIDS[ellps]
    f = 1.0 / inv_f
    e2 = f * (2.0 - f)
    return a, e2, e2 / (1.0 - e2)


def _meridional_arc(phi: float, a: float, e2: float) -> float:
    """Distance from the equator to latitude ``phi`` (radians) on the ellipsoid."""
    e4 = e2 * e2
    e6 = e4 * e2
    return a * (
        (1 - e2 / 4 - 3 * e4 / 64 - 5 * e6 / 256) * phi
        - (3 * e2 / 8 + 3 * e4 / 32 + 45 * e6 / 1024) * math.sin(2 * phi)
        + (15 * e4 / 256 + 45 * e6 / 1024) * math.sin(4 * phi)
        - (35 * e6 / 3072) * math.sin(6 * phi)
    )


def tmerc_forward(
    lat: float,
    lon: float,
    proj: Projection | Mapping | str,
) -> tuple[float, float]:
    """``(lat, lon)`` in degrees -> DCS ``(x, z)`` in metres.

    ``proj`` is a ``Projection``, a manifest ``projection`` block, or a theatre
    name from :data:`THEATRES`.
    """
    if isinstance(proj, str):
        proj = projection_for(proj)
    p = _as_projection(proj)
    a, e2, ep2 = _figure(p.ellps)

    phi = math.radians(lat)
    d_lam = math.radians(lon - p.lon_0)
    sin_phi = math.sin(phi)
    cos_phi = math.cos(phi)
    tan_phi = math.tan(phi)

    n = a / math.sqrt(1.0 - e2 * sin_phi * sin_phi)
    t = tan_phi * tan_phi
    c = ep2 * cos_phi * cos_phi
    aa = cos_phi * d_lam
    m = _meridional_arc(phi, a, e2)

    east = p.x_0 + p.k_0 * n * (
        aa
        + (1 - t + c) * aa**3 / 6
        + (5 - 18 * t + t * t + 72 * c - 58 * ep2) * aa**5 / 120
    )
    north = p.y_0 + p.k_0 * (
        m
        + n * tan_phi * (
            aa**2 / 2
            + (5 - t + 9 * c + 4 * c * c) * aa**4 / 24
            + (61 - 58 * t + t * t + 600 * c - 330 * ep2) * aa**6 / 720
        )
    )
    return north, east


def _newton_refine(
    x: float, z: float, p: Projection, lat: float, lon: float, steps: int = 2
) -> tuple[float, float]:
    """Polish a ``(lat, lon)`` guess against :func:`tmerc_forward`.

    The truncated series inverse is accurate to well under a millimetre near the
    central meridian but drifts to decimetres at a theatre's far edge. Two
    Newton steps against the forward make the pair agree to micrometres, which is
    what re-projecting a baked tile back onto a track position needs.
    """
    h = 1e-6
    for _ in range(steps):
        fx, fz = tmerc_forward(lat, lon, p)
        dx, dz = x - fx, z - fz
        if abs(dx) < 1e-9 and abs(dz) < 1e-9:
            break
        ax, az = tmerc_forward(lat + h, lon, p)
        bx, bz = tmerc_forward(lat, lon + h, p)
        j11, j21 = (ax - fx) / h, (az - fz) / h
        j12, j22 = (bx - fx) / h, (bz - fz) / h
        det = j11 * j22 - j12 * j21
        if det == 0.0:
            break
        d_lat = (dx * j22 - dz * j12) / det
        d_lon = (dz * j11 - dx * j21) / det
        lat += d_lat
        lon += d_lon
    return lat, lon


def tmerc_inverse(
    x: float,
    z: float,
    proj: Projection | Mapping | str,
) -> tuple[float, float]:
    """DCS ``(x, z)`` in metres -> ``(lat, lon)`` in degrees."""
    if isinstance(proj, str):
        proj = projection_for(proj)
    p = _as_projection(proj)
    a, e2, ep2 = _figure(p.ellps)

    e1 = (1.0 - math.sqrt(1.0 - e2)) / (1.0 + math.sqrt(1.0 - e2))
    mu = (x - p.y_0) / (p.k_0 * a * (1 - e2 / 4 - 3 * e2**2 / 64 - 5 * e2**3 / 256))
    phi1 = (
        mu
        + (3 * e1 / 2 - 27 * e1**3 / 32) * math.sin(2 * mu)
        + (21 * e1**2 / 16 - 55 * e1**4 / 32) * math.sin(4 * mu)
        + (151 * e1**3 / 96) * math.sin(6 * mu)
        + (1097 * e1**4 / 512) * math.sin(8 * mu)
    )

    sin_phi1 = math.sin(phi1)
    cos_phi1 = math.cos(phi1)
    tan_phi1 = math.tan(phi1)

    c1 = ep2 * cos_phi1 * cos_phi1
    t1 = tan_phi1 * tan_phi1
    n1 = a / math.sqrt(1.0 - e2 * sin_phi1 * sin_phi1)
    r1 = a * (1.0 - e2) / (1.0 - e2 * sin_phi1 * sin_phi1) ** 1.5
    d = (z - p.x_0) / (n1 * p.k_0)

    phi = phi1 - (n1 * tan_phi1 / r1) * (
        d**2 / 2
        - (5 + 3 * t1 + 10 * c1 - 4 * c1 * c1 - 9 * ep2) * d**4 / 24
        + (61 + 90 * t1 + 298 * c1 + 45 * t1 * t1 - 252 * ep2 - 3 * c1 * c1) * d**6 / 720
    )
    d_lam = (
        d
        - (1 + 2 * t1 + c1) * d**3 / 6
        + (5 - 2 * c1 + 28 * t1 - 3 * c1 * c1 + 8 * ep2 + 24 * t1 * t1) * d**5 / 120
    ) / cos_phi1
    return _newton_refine(x, z, p, math.degrees(phi), p.lon_0 + math.degrees(d_lam))
