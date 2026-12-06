"""Pins for the manifest a terrain's ``beacons.lua`` produces.

The airfields are the only part of a theatre DCS ships in plain text, so they carry the
placement: these tests hold the derived square to the reader's own rules — every airfield
plus the leeway inside the bounds, the bounds inside the covered square, the origin on the
tiles' own grid — and hold the refusal for a theatre the projection table does not know.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "services" / "radar" / "cli"))

import make_manifest as mm  # noqa: E402
from build_tiles import parse_beacons  # noqa: E402
from services.radar.grid import covered_bounds, m_per_px, validate_manifest  # noqa: E402

BEACONS = """\
beacons = {
\t{
\t\tdisplay_name = _('NORTHFIELD');
\t\tbeaconId = 'airfield1_0';
\t\tposition = { 200000.0, 15.0, -100000.0 }
\t},
\t{
\t\tdisplay_name = _('NORTHFIELD');
\t\tbeaconId = 'airfield1_1';
\t\tposition = { 210000.0, 12.0, -100000.0 }
\t},
\t{
\t\tdisplay_name = _('SOUTHFIELD');
\t\tbeaconId = 'airfield2_0';
\t\tposition = { -140000.0, 8.0, 260000.0 }
\t},
}
"""


@pytest.fixture()
def beacons(tmp_path):
    path = tmp_path / "beacons.lua"
    path.write_text(BEACONS, encoding="utf-8")
    return path


def test_the_airfields_are_read_as_one_centre_each(beacons):
    airbases = parse_beacons(beacons)
    assert [base["name"] for base in airbases] == ["NORTHFIELD", "SOUTHFIELD"]
    assert airbases[0]["x"] == pytest.approx(205000.0)


def test_every_airfield_plus_its_leeway_is_inside_the_bounds(beacons):
    airbases = parse_beacons(beacons)
    manifest = mm.make_manifest("Caucasus", airbases, leeway=50_000)
    bounds = manifest["bounds"]
    for base in airbases:
        assert bounds["min_x"] <= base["x"] - 50_000
        assert base["x"] + 50_000 <= bounds["max_x"]
        assert bounds["min_z"] <= base["z"] - 50_000
        assert base["z"] + 50_000 <= bounds["max_z"]


def test_the_manifest_a_terrain_produces_is_one_the_reader_accepts(beacons):
    airbases = parse_beacons(beacons)
    manifest = mm.make_manifest("Kola", airbases)
    assert validate_manifest(manifest)["theatre_id"] == "Kola"
    covered = covered_bounds(manifest)
    bounds = manifest["bounds"]
    assert covered["min_x"] <= bounds["min_x"] and bounds["max_x"] <= covered["max_x"]
    assert covered["min_z"] <= bounds["min_z"] and bounds["max_z"] <= covered["max_z"]


def test_the_square_is_a_power_of_two_and_the_origin_sits_on_a_deepest_tile(beacons):
    airbases = parse_beacons(beacons)
    manifest = mm.make_manifest("Kola", airbases)
    extent = manifest["extent"]
    assert extent & (extent - 1) == 0
    step = extent / 2 ** max(manifest["levels"])
    assert manifest["origin"]["x"] % step == 0
    assert manifest["origin"]["z"] % step == 0
    assert m_per_px(manifest, max(manifest["levels"])) > 0


def test_a_wider_leeway_widens_the_bounds_by_exactly_that_much(beacons):
    airbases = parse_beacons(beacons)
    tight = mm.make_manifest("Kola", airbases, leeway=10_000)["bounds"]
    wide = mm.make_manifest("Kola", airbases, leeway=100_000)["bounds"]
    assert tight["min_x"] - wide["min_x"] == 90_000
    assert wide["max_z"] - tight["max_z"] == 90_000


def test_a_theatre_with_no_projection_is_refused_before_anything_is_written(beacons):
    airbases = parse_beacons(beacons)
    with pytest.raises(KeyError) as refusal:
        mm.make_manifest("Atlantis", airbases)
    assert "projection" in str(refusal.value).lower() or "unknown theatre" in str(refusal.value)


def test_no_airfields_is_an_error_not_an_empty_theatre():
    with pytest.raises(ValueError):
        mm.grid_from_airbases([])


def test_a_terrain_folder_name_resolves_to_the_theatre_a_mission_reports(beacons):
    """The file is looked up by the mission's ``map`` (``SinaiMap``), not the folder (``Sinai``)."""
    airbases = parse_beacons(beacons)
    assert mm.make_manifest("Sinai", airbases)["theatre_id"] == "SinaiMap"
