"""Pins for the theatre manifest and the tile grid it describes (Slice D, §5.3–§5.4).

The manifest is the only thing that turns a theatre into a map, so these tests hold
it to the rules DESIGN.md §5.3 states, and hold the tile arithmetic to the quadtree
in §5.1 — including the parts the page relies on: a world point resolves to the same
metres at every level, and an illegal ``z/tx/ty`` never resolves at all.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from radar_fixtures import CAUCASUS_AIRFIELDS, caucasus_manifest

from services.radar.grid import (
    ManifestError,
    covered_bounds,
    latlon_to_world,
    m_per_px,
    read_manifest,
    tile_bounds,
    tile_count,
    tile_path,
    tile_size,
    tile_xy,
    tiles_per_side,
    valid_tile,
    validate_manifest,
    write_manifest,
)

MANIFEST = caucasus_manifest()


def mutated(**changes):
    data = copy.deepcopy(MANIFEST)
    data.update(changes)
    return data


# ----------------------------------------------------------------- manifest rules


def test_a_generated_manifest_validates_and_round_trips_through_disk(tmp_path):
    path = write_manifest(tmp_path, MANIFEST)
    assert path == tmp_path / "caucasus" / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["theatre"] == "Caucasus"


def test_the_package_ships_no_manifest(tmp_path):
    """A manifest describes the tiles beside it and the terrain it was derived from.

    Shipping one in the package would go stale the moment a machine's DCS differed — so the tile
    directory is the only place one may live.
    """
    package = Path(__file__).resolve().parents[1] / "services" / "radar"
    assert not [p for p in package.rglob("*.json") if ".cache" not in p.parts]


def test_manifest_names_the_theatre_the_projection_and_the_axes():
    assert MANIFEST["theatre"] == MANIFEST["theatre_id"] == "Caucasus"
    assert MANIFEST["projection"]["lon_0"] == 33
    assert MANIFEST["projection"]["k_0"] == 0.9996
    assert MANIFEST["projection"]["ellps"] == "WGS84"
    assert MANIFEST["axes"] == {"x": "north", "z": "east"}


def test_bounds_sit_inside_the_covered_square():
    cov = covered_bounds(MANIFEST)
    b = MANIFEST["bounds"]
    assert cov["min_x"] <= b["min_x"] < b["max_x"] <= cov["max_x"]
    assert cov["min_z"] <= b["min_z"] < b["max_z"] <= cov["max_z"]


def test_origin_is_the_north_west_corner_of_the_covered_square():
    o = MANIFEST["origin"]
    cov = covered_bounds(MANIFEST)
    assert cov["max_x"] == o["x"]
    assert cov["min_z"] == o["z"]
    # the leeway puts the square around the bounds, never inside them
    assert MANIFEST["bounds"]["max_x"] <= o["x"]
    assert MANIFEST["bounds"]["min_z"] >= o["z"]


def test_extent_is_a_power_of_two_and_the_levels_are_contiguous():
    extent = MANIFEST["extent"]
    assert extent == 2**20
    assert MANIFEST["levels"] == list(range(7))
    assert tiles_per_side(6) == 64
    assert tile_count({"levels": MANIFEST["levels"]}) == 1 + 4 + 16 + 64 + 256 + 1024 + 4096


def test_resolution_is_round_at_every_level():
    assert [m_per_px(MANIFEST, level) for level in MANIFEST["levels"]] == [
        4096,
        2048,
        1024,
        512,
        256,
        128,
        64,
    ]


def test_source_carries_a_licence_and_an_attribution():
    """The default base is Natural Earth; the manifest says so, with its terms and attribution."""
    source = MANIFEST["source"]
    assert source["licence"] == "public-domain"
    assert "Natural Earth" in source["attribution"]
    # the fingerprint of what the manifest was derived from, so a stale tile set can be detected
    assert MANIFEST["evidence"]["sha256"].startswith("sha256:")
    assert MANIFEST["evidence"]["points"] == len(CAUCASUS_AIRFIELDS)


@pytest.mark.parametrize(
    "changes",
    [
        {"tile_px": 512},
        {"format": "jpg"},
        {"levels": [0, 1, 2, 4]},
        {"levels": [1, 2, 3]},
        {"extent": 1000000},
        {"axes": {"x": "east", "z": "north"}},
        {"checksum": "md5:abc"},
        {"source": {**MANIFEST["source"], "licence": ""}},
        {"source": {**MANIFEST["source"], "attribution": "   "}},
        {"projection": {**MANIFEST["projection"], "ellps": "Krasovsky"}},
        {"projection": {**MANIFEST["projection"], "k_0": 1.0}},
        {"projection": {**MANIFEST["projection"], "proj": "merc"}},
    ],
)
def test_rules_refuse_a_broken_manifest(changes):
    with pytest.raises(ManifestError):
        validate_manifest(mutated(**changes))


def test_bounds_outside_the_square_are_refused():
    cov = covered_bounds(MANIFEST)
    b = dict(MANIFEST["bounds"])
    b["min_x"] = cov["min_x"] - 1
    with pytest.raises(ManifestError):
        validate_manifest(mutated(bounds=b))
    b = dict(MANIFEST["bounds"])
    b["max_z"] = cov["max_z"] + 1
    with pytest.raises(ManifestError):
        validate_manifest(mutated(bounds=b))


def test_a_missing_source_key_is_refused():
    source = dict(MANIFEST["source"])
    del source["attribution"]
    with pytest.raises(ManifestError):
        validate_manifest(mutated(source=source))


def test_an_unknown_theatre_has_no_manifest(tmp_path):
    assert read_manifest(tmp_path, "Atlantis") is None


# ------------------------------------------------------------------- tile grid


def test_level_zero_is_one_tile_covering_the_whole_extent():
    box = tile_bounds(MANIFEST, 0, 0, 0)
    cov = covered_bounds(MANIFEST)
    assert box == {"min_x": cov["min_x"], "max_x": cov["max_x"], "min_z": cov["min_z"], "max_z": cov["max_z"]}
    assert tile_size(MANIFEST, 0) == 1048576


def test_row_zero_is_the_northern_edge():
    side = tiles_per_side(1)
    north = tile_bounds(MANIFEST, 1, 0, 0)
    south = tile_bounds(MANIFEST, 1, 0, 1)
    last = tile_bounds(MANIFEST, 1, 0, side - 1)
    assert north["max_x"] == MANIFEST["origin"]["x"]
    assert south["max_x"] == north["min_x"]
    assert last["min_x"] == covered_bounds(MANIFEST)["min_x"]


def test_tiles_are_half_the_extent_per_step():
    for level in (1, 3, 5):
        assert tile_size(MANIFEST, level) == MANIFEST["extent"] / 2**level


def test_a_world_point_resolves_to_the_same_metres_at_every_level():
    x, z = latlon_to_world(MANIFEST, 42.5172, 41.8622)  # Sochi, VEAF's vector
    assert MANIFEST["bounds"]["min_x"] < x < MANIFEST["bounds"]["max_x"]
    assert MANIFEST["bounds"]["min_z"] < z < MANIFEST["bounds"]["max_z"]

    for level in MANIFEST["levels"]:
        tx, ty = tile_xy(MANIFEST, x, z, level)
        assert valid_tile(MANIFEST, level, tx, ty)
        box = tile_bounds(MANIFEST, level, tx, ty)
        assert box["min_x"] <= x <= box["max_x"]
        assert box["min_z"] <= z <= box["max_z"]

        # Rebuild the point from its tile and its pixel inside that tile: the
        # page does exactly this subtraction, so a drifing grid shows up here.
        px = (z - box["min_z"]) / m_per_px(MANIFEST, level)
        py = (box["max_x"] - x) / m_per_px(MANIFEST, level)
        assert 0 <= px <= MANIFEST["tile_px"]
        assert 0 <= py <= MANIFEST["tile_px"]
        rebuilt_x = box["max_x"] - py * m_per_px(MANIFEST, level)
        rebuilt_z = box["min_z"] + px * m_per_px(MANIFEST, level)
        assert abs(rebuilt_x - x) < 1e-6
        assert abs(rebuilt_z - z) < 1e-6


def test_adjacent_tiles_meet_without_a_gap():
    for level in MANIFEST["levels"]:
        side = tiles_per_side(level)
        left = tile_bounds(MANIFEST, level, 0, 0)
        right = tile_bounds(MANIFEST, level, 1, 0)
        assert left["max_z"] == right["min_z"]
        last = tile_bounds(MANIFEST, level, side - 1, side - 1)
        assert last["max_z"] == covered_bounds(MANIFEST)["max_z"]
        assert last["min_x"] == covered_bounds(MANIFEST)["min_x"]


@pytest.mark.parametrize(
    "level,tx,ty",
    [
        (7, 0, 0),      # level not in the manifest
        (-1, 0, 0),
        (0, 1, 0),      # level 0 has exactly one tile
        (2, 4, 0),      # 2**2 == 4: index 4 is out of range
        (2, 0, 4),
        (2, -1, 0),
        (2, 0, -1),
        (True, 0, 0),
        (2, 1.0, 0),
    ],
)
def test_tile_serving_refuses_anything_outside_the_manifest(level, tx, ty):
    assert valid_tile(MANIFEST, level, tx, ty) is False


def test_tile_serving_accepts_every_legal_index():
    for level in MANIFEST["levels"]:
        side = tiles_per_side(level)
        for tx, ty in ((0, 0), (side - 1, side - 1), (side // 2, side // 2)):
            assert valid_tile(MANIFEST, level, tx, ty) is True


def test_tile_path_is_the_fixed_zoom_layout():
    path = tile_path(Path("/assets"), MANIFEST, 4, 11, 3)
    assert path.as_posix() == "/assets/caucasus/4/11/3.png"
