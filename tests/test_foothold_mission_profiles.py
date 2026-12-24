"""Download review tests with in-memory missions and no DCS or bot process."""
import io
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from plugins.foothold import missionoptions, missionprofiles, missions, missionweather


def archive():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("mission", b'''mission = {
            ["nested"] = {["weather"]={}, ["start_time"]=5},
            -- ["start_time"] = 42,
            ["briefing"] = [=[weather = {}]=],
            ["weather"] = {["unknown"]=123, ["wind"]={}, ["season"]={}},
            ["start_time"] = 7200,
            ["date"] = {Year=2020, Month=1, Day=1},
            ["forcedOptions"] = {["userMarks"]=true, ["other"]=false},
        }''')
        z.writestr("l10n/DEFAULT/briefing.txt", b"Original")
    return data.getvalue()


def mission_bytes(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return z.read("mission")


class Profiles(unittest.TestCase):
    def setUp(self):
        self.catalog = missionweather.catalog([], [], [])
        self.day = missionweather.builtins(self.catalog)["Clear & calm"]
        self.weather = self.day["weather"]

    def test_round_trip_weather_and_options(self):
        data = archive()
        options = missionoptions.snapshot(missionoptions.inspect(data))
        self.assertEqual(options["userMarks"], "true")
        options.update(userMarks="player", labels="2", birds="105")
        data = missionoptions.apply(data, missionoptions.inspect(data), options)
        self.weather["turbulence"] = 1.4
        self.weather["fog2"] = {"mode": 4, "manual": [
            {"time": 0, "visibility": 1000, "thickness": 100},
            {"time": 90000, "visibility": 5000, "thickness": 0}]}
        day = self.day | {"time": 23 * 3600, "date": "2024-02-29"}
        raw, edits = missionweather.prepare(data, [day, {"time": 0}])
        modified = missionweather.render(data, raw, edits[0])
        self.assertEqual(missionweather.from_miz(modified, self.catalog), day)
        self.assertEqual(missionoptions.snapshot(missionoptions.inspect(modified)), options)
        self.assertIn(b'["unknown"]=123', mission_bytes(modified))
        with zipfile.ZipFile(io.BytesIO(modified)) as z:
            self.assertEqual(z.read("l10n/DEFAULT/briefing.txt"), b"Original")
            block = missionoptions._block(z.read("options"), b"options", b"difficulty")
            self.assertEqual(block.doc.setting("block").value["labels"], 2)
        midnight = missionweather.render(data, raw, edits[1])
        self.assertEqual(mission_bytes(midnight), raw.replace(b"7200", b"0"))

    def test_imported_cloud_base_may_only_be_kept_unchanged(self):
        self.catalog["clouds"]["Preset8"] = {"min": 3780, "max": 5460}
        self.weather["clouds"].update(preset="Preset8", base=5500)
        data = archive()
        raw, edits = missionweather.prepare(data, [self.day])
        imported = missionweather.from_miz(missionweather.render(data, raw, edits[0]), self.catalog)
        original = missionweather.cloud_pair(imported)
        self.assertEqual(original, ["Preset8", 5500])
        self.assertEqual(missionweather.profile(imported, self.catalog, original=original), imported)
        imported["weather"]["clouds"]["base"] = 5499
        with self.assertRaises(ValueError):
            missionweather.profile(imported, self.catalog, original=original)

    def test_invalid_profiles(self):
        for change in ({"qnh": 791}, {"season": {"temperature": -51}}, {"turbulence": 6.1},
                       {"enable_dust": True, "dust_density": 299}, {"atmosphere_type": 1},
                       {"enable_dust": True, "dust_density": 500, "fog2": {"mode": 2}},
                       {"fog2": {"mode": 4, "manual": [{"time": 2}]}},
                       {"fog2": {"mode": 4, "manual": [{"time": 0}] * 11}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                missionweather.profile({"weather": self.weather | change}, self.catalog)
        for data in ({}, {"date": "2026-02-29"}, {"time": 86400}, {"weather": [], "time": 0}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                missionweather.profile(data, self.catalog)

    def test_file_names_revisions_and_limits(self):
        selected = [dict(name=str(i), revision="v1", tag="CLR_Day", value=self.day) for i in range(6)]
        library = {"weather": selected}
        copies = missionprofiles.outputs(library, selected[:5], "Iraq.miz")
        self.assertEqual(len(copies), 5)
        self.assertIn("Iraq_CLR_Day.miz", copies)
        self.assertIn("Iraq_CLR_Day (5).miz", copies)
        for invalid in ([], selected, selected[:1] * 2, [{"name": "0", "revision": "old"}]):
            with self.assertRaises(ValueError):
                missionprofiles.outputs(library, invalid, "Iraq.miz")


class Installation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plan = SimpleNamespace(name="Iraq.miz", directory="Missions", exists=False, data=archive(),
                                    current=SimpleNamespace(present=False), defaults="", entry="Config.lua")
        self.server = SimpleNamespace(node=object())
        self.variants = {"Day.miz": {"time": 43200}, "Night.miz": {"time": 0}}
        self.ok = missions.WriteResult(True, "path", "ok")
        self.exists = self.enterContext(patch.object(missions, "_saves_exists", new=AsyncMock(return_value=False)))
        self.install = self.enterContext(patch.object(missions, "install_mission", return_value=self.ok))
        self.config = self.enterContext(patch.object(missions, "write_updated_config", return_value=self.ok))
        self.enterContext(patch.object(missions, "proposed_config", return_value="updated"))

    async def download(self):
        return await missions.install_download(self.server, self.plan, update_config=True, variants=self.variants)

    async def test_no_profiles_preserves_package(self):
        await missions.install_download(self.server, self.plan, update_config=False)
        self.install.assert_awaited_once_with(self.server, "Iraq.miz", self.plan.data)
        self.config.assert_not_awaited()

    async def test_second_conflict_prevents_first_write(self):
        self.exists.side_effect = [False, True]
        result, config = await self.download()
        self.assertEqual(result.status, "already_present")
        self.assertEqual(result.path, "Night.miz")
        self.assertIsNone(config)
        self.install.assert_not_awaited()
        self.config.assert_not_awaited()

    async def test_failed_second_write_reports_first_and_skips_config(self):
        self.install.side_effect = [self.ok, missions.WriteResult(False, "Night.miz", "write_failed")]
        with self.assertRaisesRegex(ValueError, "Installed only Day.miz.*Night.miz"):
            await self.download()
        self.config.assert_not_awaited()

    async def test_single_config_write_after_both_missions(self):
        self.assertEqual(await self.download(), (self.ok, self.ok))
        self.assertEqual(self.install.await_count, 2)
        for call, (name, value) in zip(self.install.await_args_list, self.variants.items()):
            self.assertEqual(call.args[1], name)
            self.assertIn(f'["start_time"] = {value["time"]},'.encode(), mission_bytes(call.args[2]))
        self.config.assert_awaited_once()
