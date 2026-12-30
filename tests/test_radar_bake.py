"""Pins for the automatic bake: what is installed, what is missing, and what resumes.

The bake is the only part of the radar that touches the network at length, and it is the only
one that runs without a person at the keyboard — so these tests hold the two properties that
make it safe: the plan is derived from what is ON DISK (a restart continues instead of
repeating), and one worker at a time is enforced by a lock that a dead owner cannot keep.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from services.radar import bake
from radar_fixtures import caucasus_manifest

from services.radar.grid import tile_path

BEACONS = """\
beacons = {
\t{ display_name = _('NORTHFIELD'); beaconId = 'airfield1_0';
\t  position = { 200000.0, 15.0, -100000.0 } },
\t{ display_name = _('SOUTHFIELD'); beaconId = 'airfield2_0';
\t  position = { -140000.0, 8.0, 260000.0 } },
}
"""


def _install(tmp_path, names=("Caucasus", "Kola", "NoSuchMap")) -> Path:
    """A fake DCS install: every name gets ``Mods/terrains/<name>/beacons.lua``."""
    home = tmp_path / "DCS World"
    for name in names:
        folder = home / "Mods" / "terrains" / name
        folder.mkdir(parents=True)
        (folder / "beacons.lua").write_text(BEACONS, encoding="utf-8")
    return home


def test_only_terrains_with_beacons_and_a_known_projection_are_seen(tmp_path):
    home = _install(tmp_path)
    (home / "Mods" / "terrains" / "Broken").mkdir()
    found = bake.installed_terrains(home)
    assert set(found) == {"Caucasus", "Kola"}
    assert found["Kola"].name == "beacons.lua"


def test_a_terrain_folder_name_resolves_to_the_theatre_name(tmp_path):
    """The folder says ``GermanyColdWar``; the manifest and the mission say ``GermanyCW``."""
    home = _install(tmp_path, names=("GermanyColdWar",))
    assert list(bake.installed_terrains(home)) == ["GermanyCW"]


def test_tiles_are_missing_until_every_deepest_tile_exists(tmp_path):
    manifest = caucasus_manifest()
    manifest = {**manifest, "levels": [0, 1]}
    root = tmp_path / "radar"
    assert bake.tiles_built(root, manifest) is False
    for tx in range(2):
        for ty in range(2):
            path = tile_path(root, manifest, 1, tx, ty)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
    assert bake.tiles_built(root, manifest) is True


def test_the_plan_writes_the_manifest_a_new_terrain_needs(tmp_path):
    """The manifest lands beside the tiles it describes — never in the package."""
    home = _install(tmp_path, names=("Kola",))
    root = tmp_path / "radar"
    jobs = bake.plan(root, home)
    assert [job.theatre for job in jobs] == ["Kola"]
    written = json.loads((root / "kola" / "manifest.json").read_text(encoding="utf-8"))
    assert written["theatre_id"] == "Kola"
    assert written["bounds"]["min_x"] <= -140000
    # nothing generated lands in the package or anywhere but the tile root
    assert sorted(p.name for p in root.iterdir()) == ["kola"]


def test_a_second_plan_is_empty_once_the_manifest_exists_and_tiles_are_there(tmp_path):
    """The plan is read from disk: that is what makes a restart continue rather than repeat."""
    home = _install(tmp_path, names=("Kola",))
    root = tmp_path / "radar"
    first = bake.plan(root, home)
    assert len(first) == 1

    manifest = first[0].manifest
    for level in manifest["levels"]:
        side = 2 ** level
        for tx in range(side):
            for ty in range(side):
                path = tile_path(root, manifest, level, tx, ty)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")

    assert bake.plan(root, home) == []


def test_the_lock_is_taken_once_and_a_dead_owner_does_not_hold_it(tmp_path):
    class Node:
        config_dir = str(tmp_path / "config")
        instances: dict = {}

    runner = bake.BakeRunner(Node(), tmp_path / "radar")
    assert runner._acquire() is True
    assert runner._acquire() is False, "a second worker took a held lock"
    runner.lock_path().write_text("999999999", encoding="utf-8")  # a pid that cannot exist
    runner._release()
    assert runner._acquire() is True
    runner._release()


def test_one_job_per_theatre_even_when_two_instances_share_the_install(tmp_path):
    home = _install(tmp_path, names=("Kola",))

    class Instance:
        def __init__(self, path):
            self.home = str(path)

    class Node:
        config_dir = str(tmp_path / "config")
        instances = {"A": Instance(home), "B": Instance(home)}

    runner = bake.BakeRunner(Node(), tmp_path / "radar")
    assert [job.theatre for job in runner.jobs()] == ["Kola"]
    assert os.path.basename(Node.config_dir) == "config"


TOWNS = """\
towns = {
["Bayeux"] = { latitude = 49.28, longitude = -0.70, display_name = _("Bayeux")},
["Caen"] = { latitude = 49.18, longitude = -0.37, display_name = _("Caen")},
}
"""


def test_a_terrain_with_empty_beacons_is_placed_from_its_towns(tmp_path):
    """Normandy, TheChannel and MarianasWWII ship an empty beacons.lua; their towns place them."""
    folder = tmp_path / "DCS World" / "Mods" / "terrains" / "Normandy"
    (folder / "Map").mkdir(parents=True)
    (folder / "beacons.lua").write_text("beacons = {\n}\n", encoding="utf-8")
    (folder / "Map" / "towns.lua").write_text(TOWNS, encoding="utf-8")
    jobs = bake.plan(tmp_path / "radar", tmp_path / "DCS World")

    assert [job.theatre for job in jobs] == ["Normandy"]
    assert "towns.lua" in str(jobs[0].manifest["source"]["layers"])


def test_a_terrain_with_no_plain_positions_is_skipped_not_crashed(tmp_path):
    folder = tmp_path / "DCS World" / "Mods" / "terrains" / "Normandy"
    folder.mkdir(parents=True)
    (folder / "beacons.lua").write_text("beacons = {\n}\n", encoding="utf-8")

    assert bake.plan(tmp_path / "radar", tmp_path / "DCS World") == []


@pytest.mark.asyncio
async def test_a_theatre_is_baked_in_a_child_and_its_output_is_logged(tmp_path, monkeypatch, caplog):
    """The bake runs OUTSIDE the bot's loop: the child is spawned, its lines logged, its exit read."""
    stub = tmp_path / "stub.py"
    stub.write_text("print('stub bake: cutting tiles')\n", encoding="utf-8")
    monkeypatch.setattr(bake, "REPO", tmp_path)
    monkeypatch.setattr(bake, "BUILD_SCRIPT", Path("stub.py"))

    class Node:
        config_dir = str(tmp_path / "config")
        instances: dict = {}

    runner = bake.BakeRunner(Node(), tmp_path / "radar")
    manifest = bake.build_manifest(
        "Kola", [{"name": "A", "x": 0.0, "z": 0.0, "beacons": 1}])
    job = bake.BakeJob("Kola", tmp_path / "Beacons.lua", manifest)

    with caplog.at_level("INFO"):
        assert await runner._bake(job) is True
    assert any("stub bake: cutting tiles" in record.message for record in caplog.records)


def test_the_node_installation_is_scanned_not_only_the_instance_homes(tmp_path):
    """A DCS instance's `home` is its Saved Games folder; the terrains live in DCS/installation.

    Scanning only the homes found nothing on a standard install and the bake gave up in silence.
    """
    install = _install(tmp_path / "install", names=("Kola",))
    saves = tmp_path / "Saved Games" / "DCS_MERCS"
    saves.mkdir(parents=True)

    class Instance:
        home = str(saves)

    class Node:
        config_dir = str(tmp_path / "config")
        installation = str(install)
        instances = {"MERCS": Instance()}

    runner = bake.BakeRunner(Node(), tmp_path / "radar")

    assert runner.installs()[0] == install
    assert [job.theatre for job in runner.jobs()] == ["Kola"]


def test_an_instance_with_its_own_install_is_honoured_as_well(tmp_path):
    install = _install(tmp_path / "install", names=("Kola",))
    portable = _install(tmp_path / "portable", names=("Caucasus",))

    class Instance:
        home = str(portable)

    class Node:
        config_dir = str(tmp_path / "config")
        installation = str(install)
        instances = {"P": Instance()}

    assets = tmp_path / "assets"
    assets.mkdir()
    runner = bake.BakeRunner(Node(), tmp_path / "radar")
    assert sorted(job.theatre for job in runner.jobs()) == ["Caucasus", "Kola"]


def test_the_bake_runs_on_a_loop_that_cannot_spawn_subprocesses(tmp_path, monkeypatch, caplog):
    """Windows: the bot's selector loop answers NotImplementedError to an asyncio child.

    That is the loop every Windows node runs — psycopg and the Discord clients need it — so a bake
    built on ``asyncio.create_subprocess_exec`` fails on every Windows install with a bare
    NotImplementedError and the tiles are never cut. The child must be spawned portably.
    """
    import asyncio

    stub = tmp_path / "stub.py"
    stub.write_text("print('stub bake: cutting tiles')\n", encoding="utf-8")
    monkeypatch.setattr(bake, "REPO", tmp_path)
    monkeypatch.setattr(bake, "BUILD_SCRIPT", Path("stub.py"))

    class Node:
        config_dir = str(tmp_path / "config")
        instances: dict = {}

    runner = bake.BakeRunner(Node(), tmp_path / "radar")
    manifest = bake.build_manifest("Kola", [{"name": "A", "x": 0.0, "z": 0.0, "beacons": 1}])
    job = bake.BakeJob("Kola", tmp_path / "Beacons.lua", manifest)

    class SelectorOnly(asyncio.SelectorEventLoop):
        async def _make_subprocess_transport(self, *args, **kwargs):  # the Windows policy's shape
            raise NotImplementedError

    loop = SelectorOnly()
    try:
        asyncio.set_event_loop(loop)
        with caplog.at_level("INFO"):
            assert loop.run_until_complete(runner._bake(job)) is True
    finally:
        asyncio.set_event_loop(None)
        loop.close()
    assert any("stub bake: cutting tiles" in record.message for record in caplog.records)


def _bake_all(root, home):
    """Cut every tile of the plan, the way a finished bake leaves the tree."""
    jobs = bake.plan(root, home)
    for job in jobs:
        for level in job.manifest["levels"]:
            side = 2 ** level
            for tx in range(side):
                for ty in range(side):
                    path = tile_path(root, job.manifest, level, tx, ty)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"x")
    return jobs


def test_a_changed_terrain_makes_its_tiles_stale(tmp_path):
    """A DCS update that moves an airfield changes the fingerprint, so the tiles are cut again.

    The manifest is derived from the install, never shipped, so this is the only way a map change
    can be noticed — and the sources are reused, so only the tiles are rebuilt.
    """
    home = _install(tmp_path, names=("Kola",))
    root = tmp_path / "radar"
    assert len(_bake_all(root, home)) == 1
    assert bake.plan(root, home) == []

    beacons = home / "Mods" / "terrains" / "Kola" / "beacons.lua"
    beacons.write_text(BEACONS.replace("200000.0", "260000.0"), encoding="utf-8")

    jobs = bake.plan(root, home)
    assert [job.theatre for job in jobs] == ["Kola"], "a moved airfield left the tiles stale"
    assert not (root / "kola" / "0" / "0" / "0.png").exists(), "the stale tiles were kept"


def _build_tiles_module():
    """Load services/radar/cli/build_tiles.py by path — it is a command, not an importable package."""
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "services" / "radar" / "cli" / "build_tiles.py"
    spec = importlib.util.spec_from_file_location("radar_build_tiles_for_tests", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_two_theatres_do_not_share_an_osm_cache_cell(tmp_path, monkeypatch):
    """The cache used to be named by the cell's INDEX, so theatre #2 read theatre #1's coastline.

    The data is valid OSM — it is just the wrong part of the world — so nothing else would have
    caught it: only a naming rule and this test.
    """
    from services.radar.projection import projection_for

    bt = _build_tiles_module()
    bt._PROJ = projection_for("Caucasus").as_dict()

    asked: list[str] = []

    def fake_overpass(query: str) -> dict:
        asked.append(query)
        return {"elements": [{"id": len(asked)}]}

    monkeypatch.setattr(bt, "overpass", fake_overpass)
    cache = tmp_path / ".cache"
    caucasus = {"min_x": -560000, "max_x": 262144, "min_z": -163840, "max_z": 884736}
    first = bt.fetch_osm_layer("coast", "coast({bb})", caucasus, cache)

    # a second theatre with a projection of its own: Marianas sits at 145 E, not 33 E
    bt._PROJ = projection_for("MarianaIslands").as_dict()
    marianas = {"min_x": -49894, "max_x": 230194, "min_z": -49716, "max_z": 152145}
    second = bt.fetch_osm_layer("coast", "coast({bb})", marianas, cache)

    assert first["elements"] != second["elements"], "the second theatre reused the first's cells"
    names = sorted(p.name for p in (cache / "osm" / "coast").glob("*.json"))
    assert len(names) == len(set(names)), "two cells share one cache file"


def _small_manifest(proj: dict, *, extent: int = 4096) -> dict:
    return {"origin": {"x": 0, "z": 0}, "extent": extent, "projection": proj,
            "bounds": {"min_x": -extent, "max_x": 0, "min_z": 0, "max_z": extent}}


def _ring(proj: dict, extent: int, size: int, corners: list[tuple[int, int]]) -> list[list[float]]:
    """A lon/lat ring whose corners are pixel corners (col, row) of a ``size``-pixel canvas."""
    from services.radar.projection import tmerc_inverse

    scale = size / extent
    ring = []
    for col, row in corners:
        x = -row / scale
        z = col / scale
        lat, lon = tmerc_inverse(x, z, proj)
        ring.append([lon, lat])
    ring.append(ring[0])
    return ring


def test_land_water_is_filled_from_the_land_polygons_not_a_north_anchor():
    """A sea north of the square used to invert every column south of it (the Syria seam).

    The land polygons fill the land itself, so the mask does not depend on what lies north: a
    polygon interior is land, its hole is water, and everything outside it is water.
    """
    from services.radar.projection import projection_for

    bt = _build_tiles_module()
    proj = projection_for("Caucasus").as_dict()
    size, extent = 64, 4096
    manifest = _small_manifest(proj, extent=extent)
    land = {"type": "FeatureCollection", "features": [{
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [
            _ring(proj, extent, size, [(16, 16), (48, 16), (48, 48), (16, 48)]),
            _ring(proj, extent, size, [(28, 28), (36, 28), (36, 36), (28, 36)]),
        ]},
    }]}

    water = bt.water_from_land(land, manifest, size)

    assert water.shape == (size, size)
    assert bool(water[20, 20]) is False, "the polygon interior is not land"
    assert bool(water[32, 32]) is True, "the polygon's hole is not water"
    assert bool(water[2, 2]) is True, "outside every polygon is not water"


def test_the_natural_earth_bake_reads_the_land_layer(tmp_path, monkeypatch):
    """The sea mask of the natural_earth source comes from ne_10m_land, never from the coast line."""
    from services.radar.projection import projection_for

    bt = _build_tiles_module()
    asked: list[str] = []

    def fake_ne_data(layer: str, cache: Path) -> dict:
        asked.append(layer)
        return {"features": []}

    monkeypatch.setattr(bt, "_ne_data", fake_ne_data)
    bt.ne_land_mask(_small_manifest(projection_for("Caucasus").as_dict()), tmp_path, 32)

    assert asked == ["land"]
    assert bt.NE_FILES["land"] == "physical/ne_10m_land.json"


def test_stopping_the_bot_takes_the_bake_child_down(tmp_path, monkeypatch):
    """A stop must not leave a bake running behind it.

    The bake is a child process, so a bot that goes away without taking it down leaves an orphan
    that keeps writing tiles and holds the one-worker lock: the next start then reports "another
    bake is running" and serves a half-built map with no way to tell why.
    """
    import asyncio

    stub = tmp_path / "slow.py"
    stub.write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
    monkeypatch.setattr(bake, "REPO", tmp_path)
    monkeypatch.setattr(bake, "BUILD_SCRIPT", Path("slow.py"))

    class Node:
        config_dir = str(tmp_path / "config")
        instances: dict = {}

    runner = bake.BakeRunner(Node(), tmp_path / "radar")
    manifest = bake.build_manifest("Kola", [{"name": "A", "x": 0.0, "z": 0.0, "beacons": 1}])
    job = bake.BakeJob("Kola", tmp_path / "Beacons.lua", manifest)

    seen = []
    real_popen = bake.subprocess.Popen

    def spy(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        seen.append(process)
        return process

    monkeypatch.setattr(bake.subprocess, "Popen", spy)

    async def run() -> None:
        assert runner._acquire() is True
        task = asyncio.create_task(runner._bake(job))
        await asyncio.sleep(1.0)
        assert seen and seen[0].poll() is None, "the child never started"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        runner._release()

    asyncio.run(run())

    assert seen[0].poll() is not None, "the bake child outlived the bot that started it"
    assert not runner.lock_path().exists(), "the lock still blocks the next start"


def test_tiles_from_another_recipe_are_stale(tmp_path):
    """A stored manifest from an older CUTTER is not this map's tiles.

    Re-rendering after a bug in the cutter is only possible if the tiles can be recognised as
    outdated: the airfield fingerprint is identical (the map did not move), so the recipe and the
    base source are the only things that can say "cut again".
    """
    from services.radar.manifest import RECIPE, build_manifest, same_map

    manifest = build_manifest("Kola", [{"name": "A", "x": 0.0, "z": 0.0, "beacons": 1}])
    assert same_map(manifest, manifest) is True

    older = {**manifest, "recipe": RECIPE - 1}
    assert same_map(older, manifest) is False, "tiles cut by an older recipe were kept"

    other_source = {**manifest, "source": {**manifest["source"], "key": "osm"}}
    assert same_map(other_source, manifest) is False, "tiles from another base were kept"


def test_the_bake_passes_the_configured_source_to_the_cutter(tmp_path, monkeypatch, caplog):
    """``tiles_source`` must reach build_tiles.py: a bake that ignores it silently keeps OSM.

    A wrong-but-working default would be invisible — the tiles look fine, they just take hours,
    which is exactly the report this setting exists to answer.
    """
    import asyncio

    stub = tmp_path / "echo.py"
    stub.write_text("import sys\nprint('args: ' + ' '.join(sys.argv[1:]))\n", encoding="utf-8")
    monkeypatch.setattr(bake, "REPO", tmp_path)
    monkeypatch.setattr(bake, "BUILD_SCRIPT", Path("echo.py"))

    class Node:
        config_dir = str(tmp_path / "config")
        instances: dict = {}

    runner = bake.BakeRunner(Node(), tmp_path / "radar", source="osm")
    manifest = bake.build_manifest("Kola", [{"name": "A", "x": 0.0, "z": 0.0, "beacons": 1}])
    job = bake.BakeJob("Kola", tmp_path / "Beacons.lua", manifest)
    with caplog.at_level("INFO"):
        assert asyncio.run(runner._bake(job)) is True
    assert any("--source osm" in record.message for record in caplog.records)
