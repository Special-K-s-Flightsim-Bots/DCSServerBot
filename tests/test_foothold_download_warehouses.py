"""Transfer only verified stock into a new full download on the chosen instance."""
import io
import zipfile
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.foothold import missionbatch, missions, missionwarehouse
from test_foothold_missionbatch import archive, entries, table


def _mission(stock, *, airport=4, side="blue", unit="Carrier", model="CV", group="Flight",
             link=7, theatre="Syria", label="Syria Extended", variant=missions.CONFIG_NORMAL,
             aircraft="F-16", category="plane", assigned=None):
    data = entries("v1.1" if stock == 200 else "v1.0")
    config = data.pop(missionbatch.ROOT + missions.CONFIG_NORMAL)
    data[missionbatch.ROOT + variant] = config.replace("Syria Extended", label)
    ship = dict(name="Ship", groupId=1, units={1: dict(name=unit, type=model, unitId=2)})
    plane = dict(name=group, groupId=7, units={1: dict(name="Plane", type=aircraft, unitId=8)})
    country = {"ship": dict(group={1: ship}), category: dict(group={1: plane})}
    data["mission"] = "mission=" + table(dict(theatre=theatre, coalition={side: dict(country={1: country})}))
    row = dict(aircrafts=dict(planes={assigned or aircraft: dict(linkDynTempl=link, initialAmount=stock)}))
    data["warehouses"] = "warehouses=" + table(dict(airports={airport: row}, warehouses={2: {}}))
    return archive(data)


@pytest.fixture
def download():
    missions.clear_cache()
    files = {"Missions/Test.miz": _mission(30), "Missions/.dcssb/Test.miz.orig": _mission(12)}

    async def listing(path, *, pattern, **kwargs):
        return [], ["Missions/Test.miz"] if pattern == "*.miz" else []

    async def originals(path, *, pattern):
        return [(p, 0) for p in files if p.endswith(".orig")]

    node = SimpleNamespace(name="Node", list_directory=listing, list_files=originals,
                           read_file=AsyncMock(side_effect=files.__getitem__))
    server = SimpleNamespace(name="Alpha", is_remote=True, node=node, instance=SimpleNamespace(home="home"),
                             get_missions_dir=AsyncMock(return_value="Missions"))
    plan = missions.MissionDownload("New.miz", _mission(200), "Missions", missionbatch.ROOT + missions.CONFIG_NORMAL,
                                    "", missions.TargetText("Config.lua", "", False), "Modern", False, "review")
    yield server, plan, files
    missions.clear_cache()


def _members(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert z.testzip() is None
        return {name: z.read(name) for name in z.namelist()}


@pytest.mark.asyncio
@pytest.mark.parametrize("original", [True, False])
async def test_download_uses_only_the_selected_warehouses(download, original):
    server, plan, files = download
    backup = "Missions/.dcssb/Test.miz.orig"
    if not original:
        del files[backup]
    before = files.copy()
    choice, = await missionwarehouse.choices(server, plan)
    assert choice["name"] == "Test.miz"
    updated = await missionwarehouse.apply(server, plan, choice["value"])
    expected = _members(files[backup if original else "Missions/Test.miz"])["warehouses"]
    assert _members(updated.data) == {**_members(plan.data), "warehouses": expected}
    assert expected != _members(plan.data)["warehouses"] and before == files


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    dict(airport=3), dict(side="red"), dict(unit="Other"), dict(model="Other"), dict(group="Renamed"),
    dict(link=8), dict(link=-1), dict(link=1), dict(category="vehicle"), dict(aircraft="MiG-29", assigned="F-16"),
    dict(theatre="Caucasus"), dict(label="Syria"), dict(variant=missions.CONFIG_WW2),
])
async def test_incompatible_source_is_not_offered(download, change):
    server, plan, files = download
    files["Missions/.dcssb/Test.miz.orig"] = _mission(12, **change)
    assert await missionwarehouse.choices(server, plan) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("category,aircraft,other", [("plane", "F-16", "MiG-29"), ("helicopter", "UH-1H", "UH-60")])
async def test_dynamic_assignment_needs_the_aircraft_in_the_same_group(download, category, aircraft, other):
    server, plan, files = download
    path = "Missions/.dcssb/Test.miz.orig"
    files[path] = _mission(12, category=category, aircraft=aircraft)
    target = replace(plan, data=_mission(200, category=category, aircraft=aircraft))
    choice, = await missionwarehouse.choices(server, target)
    changed = replace(plan, data=_mission(200, category=category, aircraft=other))
    assert await missionwarehouse.choices(server, changed) == []
    with pytest.raises(ValueError):
        await missionwarehouse.apply(server, changed, choice["value"])
    files[path] = _mission(12, category=category, aircraft=aircraft, link=0)
    unlinked, = await missionwarehouse.choices(server, changed)
    copied = await missionwarehouse.apply(server, changed, unlinked["value"])
    assert _members(copied.data) == {**_members(changed.data), "warehouses": _members(files[path])["warehouses"]}


@pytest.mark.asyncio
async def test_recheck_source_and_reject_unlisted_paths(download):
    server, plan, files = download
    choice, = await missionwarehouse.choices(server, plan)
    for selection in ("", "invalid:Test.miz", choice["value"].replace("Test.miz", "../Test.miz")):
        with pytest.raises(ValueError):
            await missionwarehouse.apply(server, plan, selection)
    files["Missions/.dcssb/Test.miz.orig"] = _mission(99)
    with pytest.raises(ValueError):
        await missionwarehouse.apply(server, plan, choice["value"])
    files["Missions/.dcssb/Test.miz.orig"] = b"invalid"
    assert await missionwarehouse.choices(server, plan) == []
