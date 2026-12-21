"""Offline Publisher-to-bot contract tests. No DCS files or network required."""

import io
import json
import unittest
import zipfile
import zlib
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from plugins.foothold import filesupdate, missionbatch as batch, missions, releases


def archive(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as f:
        for path, data in entries.items():
            f.writestr(path, data)
    return buf.getvalue()


def table(value):
    if isinstance(value, dict):
        return "{" + "".join(f"[{json.dumps(k)}]={table(v)}," for k, v in value.items()) + "}"
    return json.dumps(value)


def group(name, index):
    return {"name": name, "groupId": index, "units": {1: {"name": name+"-1", "unitId": index+1,
            "skill": "High"}}, "task": "CAP", "lateActivation": True}


def mission(new=False, *, static=None, zone_x=None, parent="Base", skill="High"):
    country = {"plane": {"group": {1: group("RED_A", 1)}},
               "vehicle": {"group": {1: group("Truck", 3)}}}
    country["vehicle"]["group"][1]["units"][1]["type"] = "CHAP_Atlet" if new else "CHAP_MATV"
    if new:
        aircraft = country["plane"]["group"][2] = group("RED_B", 5)
        aircraft["units"][1]["skill"] = skill
    if static:
        country["static"] = {"group": {1: static}}
    doc = {"coalition": {"red": {"country": {1: country}}},
           "triggers": {"zones": {1: {"name": parent, "type": 0},
                                  2: {"name": "Base-1", "type": 0, "x": zone_x or (20 if new else 10)}}},
           "weather": {"qnh": 720 if static else 760}}
    return ("mission=" + table(doc)).encode()


OLD = "Moose_2026-01-01.lua"
CONFIG = "Foothold Config.lua"
BINDINGS = {"ResKey_Action_1": OLD, "ResKey_Action_2": CONFIG}


def entries(tag, new=False, **kwargs):
    refs = dict(BINDINGS, ResKey_Action_1=batch.MOOSE) if new else BINDINGS
    return {"mission": mission(new, **kwargs), batch.RESOURCE: "mapResource=" + table(refs),
            batch.ROOT + refs["ResKey_Action_1"]: tag, batch.ROOT + "dictionary": "briefing",
            batch.ROOT + CONFIG: f"-- Foothold release: {tag}\n-- Foothold mission version: {tag}\n"
                                 "-- Foothold map: Syria Extended\n"}


def package(tag, data):
    miz = archive(data)
    payload = archive({"Foothold_SY.miz": miz})
    return payload, dict(tag=tag, name=f"Foothold_SY_{tag}.zip", size=len(payload),
                         sha256=filesupdate.digest(payload), miz=filesupdate.digest(miz))


class CopyTests(unittest.TestCase):
    def setUp(self):
        self.old = entries("v1.0")
        self.source, left = package("v1.0", self.old)
        self.target, right = package("v1.1", entries("v1.1", True))
        name = right["name"]
        asset = releases.ReleaseAsset(name, f"{releases.RELEASE_URL}/download/v1.1/{name}",
                                      len(self.target), right["sha256"])
        self.release = releases.Release("v1.1", {name: asset})
        change = dict(planes=1, vehicles=1, zones=1, moose="ResKey_Action_1", scripts=BINDINGS)
        self.row = dict(source=left, target=right, map="Syria Extended", change=change)
        self.rule = self.rules([self.row])["v1.0", "Syria Extended"]

    def rules(self, rows):
        raw = json.dumps(dict(schema=1, release=self.release.tag, transitions=rows)).encode()
        return batch.catalog(raw, self.release)

    def test_release_identity_and_duplicate_rows(self):
        for rows in ([self.row] * 2, [dict(self.row, source=dict(self.row["source"], name="../file.zip"))],
                     [dict(self.row, target=dict(self.row["target"], size=1))]):
            with self.assertRaises(ValueError):
                self.rules(rows)
        with self.assertRaises(ValueError):
            batch.catalog(b'{"schema":1,"schema":1}', self.release)

    def test_publisher_counts_and_both_archives_are_verified(self):
        for left, right in ((self.source[:-1], self.target), (self.source, self.target + b"!")):
            with self.assertRaises(ValueError):
                batch.prepare(self.rule, left, right)
        with self.assertRaises(ValueError):
            batch.prepare(replace(self.rule, change=dict(self.rule.change, planes=2)), self.source, self.target)

    def test_compatible_copy_and_exact_rename(self):
        plan = batch.prepare(self.rule, self.source, self.target)
        entry = batch.ROOT + CONFIG
        self.assertEqual(zlib.decompress(plan.prior_configs[entry]), self.old[entry].encode())
        static = group("f15", 10)
        local = archive({**self.old, "mission": mission(static=static), batch.ROOT+"dictionary": "local",
                         "KNEEBOARD/IMAGES/a.png": b"picture", "options": b"settings", "warehouses": b"local"})
        self.assertIsNone(batch.build_copy(plan, local, review=True))
        result = batch.build_copy(plan, local)
        with zipfile.ZipFile(io.BytesIO(result)) as f:
            self.assertEqual(batch._parse(f.read("mission")), batch._parse(mission(True, static=static)))
            self.assertEqual(f.read(batch.ROOT + batch.MOOSE), b"v1.1")
            self.assertNotIn(batch.ROOT + OLD, f.namelist())
            self.assertEqual(f.read(batch.RESOURCE), entries("v1.1", True)[batch.RESOURCE].encode())
            self.assertEqual(f.read(batch.ROOT+"dictionary"), b"local")
            self.assertEqual(f.read("KNEEBOARD/IMAGES/a.png"), b"picture")
            self.assertEqual(f.read("options"), b"settings")
            self.assertEqual(f.read("warehouses"), b"local")
        self.assertEqual(batch.build_copy(plan, local), result)

    def test_player_cartridges_survive_without_exempting_scripts_or_author_files(self):
        plan = batch.prepare(self.rule, self.source, self.target)
        name = "DTC/AH-64D BLK.II DTC_SYFH.dtc"
        local = archive({**self.old, "DTC/": b"", name: b"player\x00data", "DTC/Two.DTC": b"second"})
        self.assertIsNone(batch.build_copy(plan, local, review=True))
        with zipfile.ZipFile(io.BytesIO(batch.build_copy(plan, local))) as result:
            self.assertEqual(result.read(name), b"player\x00data")
            self.assertEqual(result.read("DTC/Two.DTC"), b"second")
        for path in ("DTC/", "DTC/extra.dtc.lua", "DTC/nested/extra.dtc", "DTC/../extra.dtc", "extra.dtc"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                batch.build_copy(plan, archive({**self.old, path: b"x"}), review=True)
        owned = replace(plan, hashes={**plan.hashes, name: filesupdate.digest(b"author")})
        with self.assertRaises(ValueError):
            batch.build_copy(owned, local, review=True)

    def test_local_conflicts_refused_during_review(self):
        plan = batch.prepare(self.rule, self.source, self.target)
        for changes in ({"mission": mission(zone_x=30)}, {"mission": mission(static=group("RED_B", 10))},
                        {"mission": mission(static=group("Mine", 5))}, {"mission": mission()+b"\nreturn nil"},
                        {batch.ROOT + OLD: "user library"}, {"../extra.png": b"bad"}, {"MISSION": b"duplicate"},
                        {batch.ROOT + "mod.lua": "extra"}, {batch.RESOURCE: "mapResource={}"}):
            with self.assertRaises(ValueError):
                batch.build_copy(plan, archive({**self.old, **changes}), review=True)

    def test_non_subzone_and_player_aircraft_denied(self):
        for args in ({"parent": "Unrelated"}, {"skill": "Client"}):
            with self.assertRaises(ValueError):
                batch._operations(batch._parse(mission(**args)), batch._parse(mission(True, **args)), self.rule.change)


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.one = batch.Item(0, None, None, output="A.miz")
        self.two = batch.Item(1, None, None, output="B.miz")
        self.server = batch.Group("Server", "Node", "Instance", False, [self.one, self.two])
        self.job = batch.Batch(None, [self.server])

    def test_shared_config_accepts_map_stamp_only_and_refuses_incompatible_defaults(self):
        entry = batch.ROOT + CONFIG
        defaults = (entries("v1.1", True)[entry] +
                    '-- ========================================\n-- Mission options\n'
                    '-- ========================================\nEra = "Modern"\nPvP = true\n')
        current = missions.TargetText("Saves/" + CONFIG, defaults.replace("Modern", "Coldwar"), True)

        def plan(text):
            return SimpleNamespace(rule=SimpleNamespace(old="v1.0", new="v1.1"),
                                   blobs={entry: zlib.compress(text.encode())}, prior_configs={})

        shared = [plan(defaults), plan(defaults.replace("Syria Extended", "Caucasus"))]
        self.assertEqual(batch.prepare_config(entry, shared, current).text, current.text)
        with self.assertRaisesRegex(ValueError, "different defaults"):
            batch.prepare_config(entry, [*shared, plan(defaults.replace("true", "false"))], current)
        with self.assertRaisesRegex(ValueError, "existing Config"):
            batch.prepare_config(entry, shared, replace(current, text="AllowedWW2Planes = {}\n"))

    def test_previous_release_distinguishes_removed_planes_from_new_ones(self):
        entry = batch.ROOT + CONFIG
        layout = ('-- ========================================\n-- Mission options\n'
                  '-- ========================================\nEra = "Coldwar"\n'
                  '-- @gui editor="bucket" installPolicy="mergeRows" visibleWhen="Era:Coldwar" '
                  'newItemPolicy="commentWhenVisible"\nPlanes = {\n    "F-5E",\n    "A-10A",\n}\n')
        original = entries("v1.0")[entry] + layout
        saved = original.replace('    "A-10A",\n', '')
        current = missions.TargetText("Saves/" + CONFIG, saved, True)
        defaults = entries("v1.1", True)[entry] + layout.replace('}\n', '    "MV-22B",\n}\n')
        plan = SimpleNamespace(rule=SimpleNamespace(old="v1.0", new="v1.1"),
                               blobs={entry: zlib.compress(defaults.encode())},
                               prior_configs={entry: zlib.compress(original.encode())})
        updated = batch.prepare_config(entry, [plan], current).text
        self.assertNotIn("A-10A", updated)
        self.assertIn('-- "MV-22B"', updated)
        other = replace(current, text=saved.replace("v1.0", "v0.9"))
        self.assertIn('-- "A-10A"', batch.prepare_config(entry, [plan], other).text)

    def test_paths(self):
        for src, dst in (("Day/Training 1.0.miz", "Day/Training 1.1.miz"), ("Night.miz", "Night_1.1.miz")):
            self.assertEqual(batch.destination(src, "v1.0", "v1.1"), dst)
        for src in ("../skip.miz", ".dcssb/Test.miz", "1.0_1.0.miz", "C:/bad.miz", "x.lua"):
            with self.assertRaises(ValueError):
                batch.destination(src, "v1.0", "v1.1")

    def test_only_selected_load_target_and_no_load_after_conflict(self):
        flags = {"0.add_rotation": "1", "0.load": "1", "0.launch": "1"}
        with self.assertRaises(ValueError):
            self.job.select(["0"], flags)
        self.job.select(["0", "1"], flags)
        self.assertEqual(self.job.immediate, [self.server])
        self.assertIs(self.server.launch, self.two)
        self.one.message = "conflict"
        self.assertFalse(self.job.immediate)
        self.job.start("writing")
        self.assertEqual(self.job.queue, [(self.server, self.two)])

    def test_duplicate_destination_or_forged_selection(self):
        self.two.output = self.one.output.lower()
        for ids in (["0", "1"], ["2"], []):
            with self.assertRaises(ValueError):
                self.job.select(ids, {})

    async def test_old_orig_blocks_rotation(self):
        server = SimpleNamespace(node=SimpleNamespace(list_files=AsyncMock(return_value=[("A.miz.orig", 1, 0)])))
        with self.assertRaises(ValueError):
            await batch._check_destination(server, "Missions/A.miz", created=True)
        self.assertIn(".dcssb/A.miz.orig", server.node.list_files.await_args.kwargs["pattern"])

    async def test_changed_source_never_writes(self):
        node = SimpleNamespace(read_file=AsyncMock(return_value=b"changed"), list_files=AsyncMock(return_value=[]))
        server = SimpleNamespace(is_remote=True, node=node,
                                 get_missions_dir=AsyncMock(return_value="Missions"))
        self.one.info = SimpleNamespace(relative_path="original.miz", path="Missions/original.miz")
        self.one.source_path = self.one.info.path
        self.one.source_hash = filesupdate.digest(b"original")
        with patch.object(missions, "_write_bytes") as writer, self.assertRaises(ValueError):
            await batch.install(server, self.one, {})
        writer.assert_not_called()

    async def test_remote_original_drives_inventory_review_and_copy(self):
        fixture = CopyTests()
        fixture.setUp()
        folder = "D:/Missions/Team.dcssb-test"
        path = folder + "/Syria 1.0.miz"
        backup = folder + "/.dcssb/Syria 1.0.miz.orig"
        dest = folder + "/Syria 1.1.miz"
        original = archive({**fixture.old, "DTC/Player.dtc": b"data", batch.ROOT + "dictionary": "local briefing"})
        data = {path: archive({**entries("v0.9"), batch.ROOT + "alarm.ogg": "sound"}),
                backup: original, backup[:-5]: b"working copy"}

        async def listing(directory, *, pattern):
            if directory == folder and pattern in (".dcssb/*.orig", ".dcssb/Syria 1.0.miz.orig") and backup in data:
                return [(backup, len(data[backup]), 1)]
            return []

        async def write(node, target, payload, **kwargs):
            self.assertEqual(target, dest)
            self.assertFalse(kwargs["overwrite"])
            data[target] = payload
            return "OK"

        node = SimpleNamespace(name="agent", list_files=listing, read_file=AsyncMock(side_effect=data.__getitem__),
                               list_directory=AsyncMock(spec=(), side_effect=[("", [path]), ("", [])]))
        server = SimpleNamespace(node=node, is_remote=True, instance=SimpleNamespace(home="D:"),
                                 get_missions_dir=AsyncMock(return_value="D:/Missions"))
        missions.clear_cache()
        self.addCleanup(missions.clear_cache)
        item, = await batch.inventory(server, fixture.rules([fixture.row]), "v1.1", 0)
        self.assertEqual((item.info.path, item.info.release, item.message), (path, "v1.0", ""))
        plans = {fixture.rule.source: batch.prepare(fixture.rule, fixture.source, fixture.target)}
        await batch.review(server, item, plans)
        # A preset rewrite during review has no bearing on the original.
        data[path] = b"live rewrite"
        with patch.object(missions, "_write_bytes", write):
            await batch.install(server, item, plans)
        self.assertEqual(data[backup], original)
        self.assertNotIn(path, [call.args[0] for call in node.read_file.await_args_list])
        with zipfile.ZipFile(io.BytesIO(data[dest])) as result:
            self.assertEqual(result.read("DTC/Player.dtc"), b"data")
            self.assertEqual(result.read(batch.ROOT + "dictionary"), b"local briefing")
            self.assertNotIn(batch.ROOT + "alarm.ogg", result.namelist())
            self.assertEqual(batch._parse(result.read("mission")), batch._parse(mission(True)))

        # A vanished backup must not switch to the live file, even if its bytes match.
        data[path] = data.pop(backup)
        with patch.object(missions, "_write_bytes") as writer, self.assertRaisesRegex(ValueError, "changed"):
            await batch.install(server, item, plans)
        writer.assert_not_called()
        # An edited original cannot be bypassed using the clean visible mission.
        data[backup] = archive({**fixture.old, batch.ROOT + OLD: "edited script"})
        with self.assertRaisesRegex(ValueError, "Modified or missing script"):
            await batch.review(server, item, plans)
        del data[backup]
        await batch.review(server, item, plans)
        self.assertEqual(item.source_path, path)
