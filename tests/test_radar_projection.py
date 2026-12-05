"""Pins for the DCS theatre projection (Slice D, DESIGN.md §5.1 and §7).

Ground truth, in order of authority:

* **VEAF's published Caucasus vector** — 42.5172 N / 41.8622 E projects to
  ``x = -252691.23432109784``, ``z = 628703.2536546878`` (JonathanTurnock/dcs-projections,
  cross-checked by VEAF/dcs-maps). The design note demands agreement within 1 m.
* **A recorded Persian Gulf frame** — DESIGN.md §0.1: 24.4234079 N / 54.6547207 E
  is the same point as ``x = -191814.92``, ``z = -162041.94``.
* **``Beacons.lua``** — DCS ships each beacon's ``position = {x, y, z}`` beside its
  ``positionGeo = {latitude, longitude}``, so the pairs below are the game's own
  forward projection, not a fitted approximation.
"""

from __future__ import annotations

import math

import pytest

from services.radar.projection import (
    THEATRES,
    Projection,
    projection_for,
    tmerc_forward,
    tmerc_inverse,
)

# (x, z, lat, lon) read from Mods/terrains/Caucasus/Beacons.lua. The beacon's own
# positionGeo carries 6 decimals (~0.1 m); the measured residual over all 164
# beacons is 0.16 m mean / 0.83 m max.
BEACONS_CAUCASUS = [
    (-1321.801758, 246748.5, 45.039907, 37.396435),       # beacon 1 of 164
    (-7477.841797, 241300.703125, 44.987288, 37.323297),  # beacon 4
    (-356584.8125, 618472.4375, 41.601731, 41.612203),    # beacon 5
    (-281827.96875, 646370.875, 42.241309, 42.03708),     # beacon 17
    (-82791.179688, 839695.25, 43.790945, 44.670692),     # beacon 50
]


def _distance(ax: float, az: float, bx: float, bz: float) -> float:
    return math.hypot(ax - bx, az - bz)


def test_veaf_caucasus_vector_within_one_metre():
    x, z = tmerc_forward(42.5172, 41.8622, "Caucasus")
    assert abs(x - (-252691.23432109784)) < 1.0
    assert abs(z - 628703.2536546878) < 1.0
    # The implementation is a series, not a fit: it lands on the published value
    # to 8 cm, so pin the real accuracy and not just the 1 m the note allows.
    assert _distance(x, z, -252691.23432109784, 628703.2536546878) < 0.1


def test_recorded_persian_gulf_frame_matches_its_own_dcs_metres():
    x, z = tmerc_forward(24.4234079, 54.6547207, "PersianGulf")
    assert abs(x - (-191814.92)) < 0.1
    assert abs(z - (-162041.94)) < 0.1


@pytest.mark.parametrize("x,z,lat,lon", BEACONS_CAUCASUS)
def test_dcs_own_beacon_pairs_project_within_one_metre(x, z, lat, lon):
    px, pz = tmerc_forward(lat, lon, "Caucasus")
    assert _distance(px, pz, x, z) < 1.0


def test_theatre_table_is_the_full_dcs_map_list():
    assert sorted(THEATRES) == [
        "Afghanistan",
        "Caucasus",
        "Falklands",
        "GermanyCW",
        "Iraq",
        "Kola",
        "MarianaIslands",
        "MarianaIslandsWWII",
        "Nevada",
        "Normandy",
        "PersianGulf",
        "SinaiMap",
        "Syria",
        "TheChannel",
    ]
    for name, proj in THEATRES.items():
        assert proj.k_0 == 0.9996, name
        assert proj.ellps == "WGS84", name


@pytest.mark.parametrize("theatre", sorted(THEATRES))
def test_round_trip_within_one_centimetre_for_every_theatre(theatre: str):
    proj = THEATRES[theatre]
    for lat in (-55.0, -30.0, 0.0, 30.0, 45.0, 60.0):
        for d_lon in (-8.0, -3.0, 0.0, 0.5, 4.0, 10.0):
            x, z = tmerc_forward(lat, proj.lon_0 + d_lon, proj)
            back_lat, back_lon = tmerc_inverse(x, z, proj)
            # 1 cm in metres, expressed through the forward direction again.
            x2, z2 = tmerc_forward(back_lat, back_lon, proj)
            assert _distance(x, z, x2, z2) < 0.01, (theatre, lat, d_lon)


def test_projection_accepts_name_mapping_and_object():
    from_name = tmerc_forward(45.0, 38.0, "Caucasus")
    from_object = tmerc_forward(45.0, 38.0, THEATRES["Caucasus"])
    from_mapping = tmerc_forward(45.0, 38.0, THEATRES["Caucasus"].as_dict())
    assert from_name == from_object == from_mapping


def test_manifest_projection_block_round_trips_as_a_dict():
    proj = THEATRES["Caucasus"]
    assert Projection(**{k: proj.as_dict()[k] for k in ("lon_0", "x_0", "y_0", "k_0")}) == proj


def test_unknown_theatre_is_refused():
    with pytest.raises(KeyError):
        projection_for("Atlantis")


def test_unknown_ellipsoid_is_refused_rather_than_assumed():
    with pytest.raises(ValueError):
        tmerc_forward(45.0, 38.0, {"lon_0": 33, "x_0": 0, "y_0": 0, "k_0": 0.9996, "ellps": "Bessel"})


def test_lat_0_other_than_zero_is_refused():
    with pytest.raises(ValueError):
        tmerc_forward(45.0, 38.0, {"lon_0": 33, "x_0": 0, "y_0": 0, "lat_0": 45, "ellps": "WGS84"})


def test_axis_order_is_north_then_east():
    """x is northing and z is easting: the dominant component follows the axis."""
    north = tmerc_forward(46.0, 38.0, "Caucasus")
    south = tmerc_forward(42.0, 38.0, "Caucasus")
    east = tmerc_forward(44.0, 42.0, "Caucasus")
    west = tmerc_forward(44.0, 36.0, "Caucasus")

    # 4 degrees of latitude on one meridian 5 degrees east of the central
    # meridian: ~444 km north; the easting shrinks by k0*N*(cos46-cos42)*5 deg
    # (~27 km), so the north-south axis dominates.
    assert north[0] - south[0] > 400000
    assert 20000 < abs(north[1] - south[1]) < 35000

    # 6 degrees of longitude on one parallel: ~481 km east, while the northing
    # moves only by the meridian convergence (~35 km).
    assert east[1] - west[1] > 450000
    assert 25000 < abs(east[0] - west[0]) < 45000
