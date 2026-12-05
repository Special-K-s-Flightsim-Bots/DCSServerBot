"""Pre-baked tile packs: what is accepted, and what is refused.

A pack is somebody else's tiles for a map this installation also has. The only thing that makes that
safe is the fingerprint: a pack cut for another version of the terrain — an added airfield, a moved
runway — would place every track by the wrong metres and look completely normal. So the tests pin
that a mismatched pack is refused, and that a pack which fails its own checksum leaves nothing behind.
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from radar_fixtures import caucasus_manifest

from services.radar import bake
from services.radar.grid import read_manifest, write_manifest
from services.radar.packs import PackError, PackSource


def _pack(tmp_path: Path, manifest: dict, *, name: str = "radar-caucasus-test.zip",
          extra: dict[str, bytes] | None = None) -> tuple[Path, dict]:
    """A pack built the way make_pack.py builds one, plus the index entry that describes it."""
    out = tmp_path / "dist"
    out.mkdir(exist_ok=True)
    archive = out / name
    files = {"manifest.json": json.dumps(manifest).encode()}
    for level in manifest["levels"]:
        files[f"{level}/0/0.png"] = b"\x89PNG\r\n\x1a\n"
    files.update(extra or {})
    with zipfile.ZipFile(archive, "w") as zf:
        for path, data in files.items():
            zf.writestr(path, data)
    entry = {"file": name, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
             "bytes": archive.stat().st_size,
             "evidence": manifest["evidence"]["sha256"], "theatre": manifest["theatre"]}
    index = out / "packs.json"
    index.write_text(json.dumps({"packs": {"Caucasus": entry}}), encoding="utf-8")
    return index, entry


def test_a_matching_pack_is_installed_with_its_manifest(tmp_path):
    manifest = caucasus_manifest()
    index, _entry = _pack(tmp_path, manifest)
    root = tmp_path / "radar"

    source = PackSource(index.as_uri())
    assert source.fetch("Caucasus", manifest["evidence"]["sha256"], root) is True

    stored = read_manifest(root, "Caucasus")
    assert stored is not None and stored["theatre_id"] == "Caucasus"
    assert (root / "caucasus" / "0" / "0" / "0.png").is_file()


def test_a_pack_for_another_version_of_the_map_is_refused(tmp_path):
    """An airfield moved on this install: the pack's grid is not this install's grid."""
    manifest = caucasus_manifest()
    index, _entry = _pack(tmp_path, manifest)
    root = tmp_path / "radar"

    source = PackSource(index.as_uri())
    assert source.fetch("Caucasus", "sha256:some-other-terrain", root) is False
    assert not (root / "caucasus").exists(), "a stale pack left tiles behind"


def test_a_pack_whose_checksum_does_not_match_is_refused(tmp_path):
    manifest = caucasus_manifest()
    index, entry = _pack(tmp_path, manifest)
    entry["sha256"] = "0" * 64
    index.write_text(json.dumps({"packs": {"Caucasus": entry}}), encoding="utf-8")
    root = tmp_path / "radar"

    assert PackSource(index.as_uri()).fetch("Caucasus", manifest["evidence"]["sha256"],
                                            root) is False
    assert not (root / "caucasus").exists()


def test_a_pack_that_tries_to_write_outside_its_directory_is_refused(tmp_path):
    manifest = caucasus_manifest()
    index, _entry = _pack(tmp_path, manifest, extra={"../escape.txt": b"nope"})
    root = tmp_path / "radar"

    assert PackSource(index.as_uri()).fetch("Caucasus", manifest["evidence"]["sha256"],
                                            root) is False
    assert not (tmp_path / "radar" / "escape.txt").exists()


def test_an_unreachable_index_is_just_no_packs(tmp_path, caplog):
    """A community that publishes nothing must still bake, not fail."""
    with caplog.at_level("INFO"):
        source = PackSource((tmp_path / "nowhere" / "packs.json").as_uri())
        assert source.index() == {}
        assert source.fetch("Caucasus", "sha256:x", tmp_path / "radar") is False


def test_a_theatre_the_index_does_not_list_is_not_fetched(tmp_path):
    manifest = caucasus_manifest()
    index, _entry = _pack(tmp_path, manifest)
    assert PackSource(index.as_uri()).fetch("Kola", manifest["evidence"]["sha256"],
                                            tmp_path / "radar") is False


def test_the_plan_prefers_a_pack_over_cutting_tiles(tmp_path):
    """The whole point: a new installation downloads the theatre instead of spending hours on it."""
    home = tmp_path / "DCS World" / "Mods" / "terrains" / "Caucasus"
    home.mkdir(parents=True)
    beacons = [{"name": "A", "x": 0.0, "z": 0.0}, {"name": "B", "x": 1000.0, "z": 1000.0}]
    from services.radar.manifest import build_manifest

    manifest = build_manifest("Caucasus", beacons)
    write_manifest(tmp_path / "dist-root", manifest)
    index, _entry = _pack(tmp_path, manifest)

    # the install's own beacons must produce the same fingerprint as the pack
    (home / "beacons.lua").write_text(
        "beacons = {\n"
        "\t{ display_name = _('A'); beaconId = 'airfield1_0'; position = { 0.0, 0.0, 0.0 } },\n"
        "\t{ display_name = _('B'); beaconId = 'airfield2_0'; position = { 1000.0, 0.0, 1000.0 } },\n"
        "}\n", encoding="utf-8")

    root = tmp_path / "radar"
    jobs = bake.plan(root, tmp_path / "DCS World", packs=PackSource(index.as_uri()))
    assert jobs == [], "the theatre was queued for a bake although a pack matched"
    assert (root / "caucasus" / "0" / "0" / "0.png").is_file()


def test_a_refused_pack_falls_through_to_a_bake_job(tmp_path):
    home = tmp_path / "DCS World" / "Mods" / "terrains" / "Caucasus"
    home.mkdir(parents=True)
    (home / "beacons.lua").write_text(
        "beacons = {\n"
        "\t{ display_name = _('A'); beaconId = 'airfield1_0'; position = { 0.0, 0.0, 0.0 } },\n"
        "}\n", encoding="utf-8")
    from services.radar.manifest import build_manifest

    pack_manifest = build_manifest("Caucasus", [{"name": "Z", "x": 900000.0, "z": 900000.0}])
    index, _entry = _pack(tmp_path, pack_manifest)

    jobs = bake.plan(tmp_path / "radar", tmp_path / "DCS World",
                     packs=PackSource(index.as_uri()))
    assert [job.theatre for job in jobs] == ["Caucasus"]
