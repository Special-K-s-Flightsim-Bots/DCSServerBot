"""Offline Publisher-to-bot contract tests. No DCS files or network required."""

import copy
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


def layout_entries(tag, new=False):
    data = entries(tag, new)
    data[batch.ROOT + CONFIG] += ('-- ========================================\n-- Mission options\n'
                                  '-- ========================================\nEra = "Modern"\nPvP = false\n')
    wind = {level: dict(speed=1, dir=2) for level in ("atGround", "at2000", "at8000")}
    zone = dict(zoneId=1, name="Base", type=0, x=1, y=2, radius=15 if new else 10)
    doc = dict(coalitions={}, coalition={}, triggers=dict(zones={1: zone}), trig={}, trigrules={},
               date=dict(Year=2020, Month=1, Day=1), start_time=0, forcedOptions={},
               weather=dict(clouds={}, wind=wind), descriptionText="", descriptionBlueTask="",
               descriptionRedTask="", descriptionNeutralsTask="", sortie="")
    data.update(mission="mission=" + table(doc), options="options={}")
    data[batch.ROOT + "dictionary"] = "dictionary={}"
    row = dict(coalition="RED", dynamicSpawn=True, jet_fuel=dict(InitFuel=100), suppliers={},
               aircrafts=dict(planes={"F-16": dict(initialAmount=7 if new else 1)}),
               weapons={1: dict(initialAmount=9 if new else 2)})
    data["warehouses"] = "warehouses=" + table(dict(airports={1: row}, warehouses={42: row}))
    return data


def package(tag, data):
    miz = archive(data)
    payload = archive({"Foothold_SY.miz": miz})
    return payload, dict(tag=tag, name=f"Foothold_SY_{tag}.zip", size=len(payload),
                         sha256=filesupdate.digest(payload), miz=filesupdate.digest(miz))


def roster_mission(raw, *, custom=False):
    """Complete the small classic fixture so the real reference checks can run."""
    doc = batch._parse(raw)
    doc.update(coalitions={"red": {1: 81}}, trigrules={},
               trig={name: {} for name in ("func", "funcStartup", "conditions", "flag", "actions")})
    country = doc["coalition"]["red"]["country"][1]
    country["id"] = 81
    for i, zone in doc["triggers"]["zones"].items():
        zone.update(zoneId=i, x=zone.get("x", 1), y=1, radius=100)
    for kind in ("vehicle", "plane"):
        for g in country[kind]["group"].values():
            g.update(x=10, y=20)
            unit = g["units"][1]
            unit.update(x=10, y=20, type=unit.get("type", "Jet"))
    slots = country["helicopter"] = {"group": {}}
    for number in (10, 20):
        g = group("Client" + str(number), number)
        g.update(x=30, y=40, lateActivation=False)
        g["units"][1].update(type="Helo", x=30, y=40, skill="Client")
        slots["group"][len(slots["group"]) + 1] = g
    if custom:
        # Delete slot one, renumber slot two and insert a locally authored client.
        first, second = slots["group"].values()
        first.update(groupId=30, name="Added")
        first["units"][1].update(unitId=31, name="Added-1")
        slots["group"] = {1: second, 2: first}
    return ("mission=" + table(doc)).encode()


def manual_fixture(data):
    """Complete classic operations with a real client route and the custom review prerequisites."""
    doc = batch._parse(roster_mission(data["mission"]))
    model = layout_entries("v1.0")
    world = batch._parse(model["mission"].encode())
    for k in ("weather", "date", "forcedOptions", "start_time", "descriptionText", "descriptionBlueTask",
              "descriptionRedTask", "descriptionNeutralsTask", "sortie"):
        doc[k] = world[k]
    doc["theatre"] = "Syria"
    client = doc["coalition"]["red"]["country"][1]["helicopter"]["group"][1]
    point = dict(x=1, y=2, type="Turning Point", action="Turning Point",
                 task=dict(id="ComboTask", params=dict(tasks={})))
    client.update(dynSpawnTemplate=True, lateActivation=True, route=dict(points={1: point, 2: dict(point, x=10)}))
    data.update(mission=("mission=" + table(doc)).encode(), options="options={}")
    data[batch.ROOT+"dictionary"] = "dictionary={}"
    data[batch.ROOT+CONFIG] += "FootholdConfigLoadedOk = true\n"
    return data


def delayed_script(data, key="ResKey_Action_88__reference"):
    doc = batch._parse(data["mission"])
    doc["trigrules"][1] = dict(predicate="triggerOnce", eventlist="",
                               rules={1: dict(predicate="c_time_after", seconds=5)},
                               actions={1: dict(predicate="a_do_script_file", file=key)})
    doc["trig"]["flag"][1] = True
    doc["trig"]["conditions"][1] = "return(c_time_after(5) )"
    doc["trig"]["actions"][1] = f'a_do_script_file(getValueResourceByKey("{key}")); mission.trig.func[1]=nil;'
    doc["trig"]["func"][1] = "if mission.trig.conditions[1]() then mission.trig.actions[1]() end"
    data.update({"mission": ("mission=" + table(doc)).encode(),
                 batch.RESOURCE: "mapResource=" + table({**BINDINGS, key: "Local.lua"}),
                 batch.ROOT + "Local.lua": b"-- preserved verbatim"})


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

    def test_mizedit_literal_fields_indices_and_spans(self):
        import luadata

        data = {"requiredModules": [], "end": False, "date": {"Day": 17},
                "slots": ["Pilot", {"name": "A-10C"}], "livery_id": "Local"}
        raw = ("mission = " + luadata.serialize(data, indent="\t")).encode()
        parsed = batch._parse(raw)
        self.assertEqual(parsed, {"requiredModules": {}, "end": False, "date": {"Day": 17},
                                  "slots": {1: "Pilot", 2: {"name": "A-10C"}}, "livery_id": "Local"})
        left, right, start, end = parsed.fields["livery_id"]
        self.assertEqual(raw[left:right], b'livery_id = "Local",')
        self.assertEqual(raw[start:end], b'"Local"')
        self.assertEqual(batch._parse(b'mission={1, [5]=3, a=4, 2}'), {1: 1, 5: 3, "a": 4, 2: 2})
        for invalid in (b'a=1,["a"]=2', b'[1]=2,3', b'1,[1]=3', b'end=1', b'a=f()', b'a=x', b'1 2'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                batch._parse(b"mission={" + invalid + b"}")

    def test_mizedit_warehouse_order_preserves_airports(self):
        import luadata
        from plugins.foothold import missionlayout

        for order in (("airports", "warehouses"), ("warehouses", "airports")):
            data = {key: {21: {"fuel": 1}, 31: {"fuel": 2}} for key in order}
            raw = ("warehouses = " + luadata.serialize(data, indent="\t")).encode()
            with patch.object(missionlayout, "_parse", wraps=batch._parse) as parse:
                cleaned = missionlayout.remove_retired_units(raw, {21})
                self.assertEqual(parse.call_count, 1)
                self.assertEqual(parse.call_args.args[1], b"units")
            del data["warehouses"][21]
            self.assertEqual(batch._parse(cleaned, b"warehouses"), data)

    def test_mizedit_retired_warehouse_keeps_implicit_unit_ids(self):
        import luadata
        from plugins.foothold import missionlayout

        for retired in ({1}, {2}, {1, 3}, {1, 2, 3}, {6}):
            with self.subTest(retired=retired):
                stock = {k: {"fuel": 10 * k} for k in (1, 2, 3, 4, 6)}
                raw = ("warehouses = " + luadata.serialize({"warehouses": stock, "airports": stock}, indent="\t")).encode()
                cleaned = missionlayout.remove_retired_units(raw, retired)
                self.assertEqual(batch._parse(cleaned, b"warehouses"), {
                    "airports": stock, "warehouses": {k: v for k, v in stock.items() if k not in retired}})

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

    def test_classic_copy_keeps_local_failures_and_applies_release_changes(self):
        def with_settings(data, **settings):
            doc = batch._parse(data["mission"])
            return dict(data, mission="mission=" + table(dict(doc, **settings)))

        source, left = package("v1.0", with_settings(self.old, failures={"Stock": dict(enable=False)}))
        target, right = package("v1.1", with_settings(entries("v1.1", True), failures={}))
        rule = replace(self.rule, old_hash=left["miz"], new_hash=right["miz"],
                       source=replace(self.rule.source, size=len(source), digest=left["sha256"]),
                       target=replace(self.rule.target, size=len(target), digest=right["sha256"]))
        plan = batch.prepare(rule, source, target)
        settings = dict(failures={"Local": dict(enable=True, prob=35)}, futureEditorSetting={"local": True})
        local = archive(with_settings(self.old, **settings))
        self.assertIsNone(batch.build_copy(plan, local, review=True))
        with zipfile.ZipFile(io.BytesIO(batch.build_copy(plan, local))) as result:
            self.assertEqual(batch._parse(result.read("mission")), dict(batch._parse(mission(True)), **settings))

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

    def test_manual_copy_replaces_changed_and_unchanged_bundled_scripts_only(self):
        extra = {"ResKey_Action_3": "zoneCommanderv2.lua", "ResKey_Action_4": "Foothold CTLD.lua"}
        zone, ctld = (batch.ROOT + name for name in extra.values())
        old, new = self.old.copy(), entries("v1.1", True)
        for data, text in ((old, "before"), (new, "after")):
            refs = batch._parse(data[batch.RESOURCE].encode(), b"mapResource")
            data[batch.RESOURCE] = "mapResource=" + table({**refs, **extra})
            data[zone], data[ctld] = text, "same in both releases"
        source, left = package("v1.0", old)
        target, right = package("v1.1", new)
        rule = replace(self.rule, old_hash=left["miz"], new_hash=right["miz"],
                       change=dict(self.rule.change, scripts={**BINDINGS, **extra}),
                       source=replace(self.rule.source, size=len(source), digest=left["sha256"]),
                       target=replace(self.rule.target, size=len(target), digest=right["sha256"]))
        plan = batch.prepare(rule, source, target, manual=True)
        auto = batch.prepare(rule, source, target)
        local = {**old, zone: "edited", ctld: "edited " + OLD, batch.ROOT + OLD: "edited MOOSE",
                 batch.ROOT + "extra.lua": "my script", "Notes/extra.bin": b"data"}
        data = archive(local)
        changes = batch.ManualChanges()
        batch._review_or_build(plan, data, review=True, manual=changes)
        self.assertEqual(changes, batch.ManualChanges())
        output = batch._review_or_build(plan, data, review=False, manual=changes)
        with zipfile.ZipFile(io.BytesIO(output)) as result:
            for name in (zone, ctld, batch.ROOT + batch.MOOSE):
                self.assertEqual(result.read(name), new[name].encode())
            self.assertNotIn(batch.ROOT + OLD, result.namelist())
            self.assertEqual(result.read(batch.ROOT + "extra.lua"), b"my script")
            self.assertEqual(result.read("Notes/extra.bin"), b"data")
        with self.assertRaises(ValueError):
            batch.build_copy(auto, archive({**old, ctld: "edited"}), review=True)
        for invalid in ({k: v for k, v in local.items() if k != ctld},
                        {**local, batch.ROOT + batch.MOOSE: "conflicting destination"},
                        {**local, batch.RESOURCE: old[batch.RESOURCE].replace("zoneCommanderv2.lua", "other.lua")},
                        {**local, batch.ROOT + "dictionary": OLD}):
            with self.assertRaises(ValueError):
                batch._review_or_build(plan, archive(invalid), review=True, manual=batch.ManualChanges())

    def test_manual_player_keys_rename_addition_and_extra_files(self):
        def case(tag, key, filename, *, insert=False, player=False):
            data = layout_entries(tag, tag == "v1.1")
            del data[batch.ROOT + (batch.MOOSE if tag == "v1.1" else OLD)]
            data[batch.ROOT + filename] = tag
            doc = batch._parse(data["mission"].encode())
            keys = [key]
            refs = {key: filename, "ResKey_Action_2": CONFIG, "ResKey_Action_7": "sound.ogg"}
            data[batch.ROOT + "sound.ogg"] = "player sound" if player else "sound"
            if insert:
                keys.append("ResKey_Action_90")
                refs[keys[-1]] = "New.lua"
                data[batch.ROOT + "New.lua"] = "new script"
            if player:
                # The author chose 90 for a new script. Both 90 and 91 are already taken locally.
                refs.update(ResKey_Action_91="My.lua", ResKey_Action_1="extra.ogg")
                data.update({batch.ROOT + "My.lua": "spare", batch.ROOT + "extra.ogg": "extra",
                             batch.ROOT + "unbound.lua": "local", "Documents/local.bin": "notes"})
            doc["maxDictId"] = 91
            doc["trig"] = {"actions": {1: "".join(f'a_do_script_file(getValueResourceByKey("{k}"));' for k in keys)}}
            doc["trigrules"] = {1: {"actions": {i: dict(predicate="a_do_script_file", file=k)
                                                for i, k in enumerate(keys, 1)}, "rules": {}}}
            data["mission"] = "mission=" + table(doc)
            data[batch.RESOURCE] = "mapResource=" + table(refs)
            return data

        old = case("v1.0", "ResKey_Action_1", "Old.lua")
        player = case("v1.0", "ResKey_Action_90", "Old.lua", player=True)
        source, left = package("v1.0", old)
        for insert in (False, True):
            filename = "Renamed.lua" if insert else "Old.lua"
            target, right = package("v1.1", case("v1.1", "ResKey_Action_5", filename, insert=insert))
            change = dict(planes=0, vehicles=0, zones=1, moose="", scripts=dict(BINDINGS, ResKey_Action_1="Old.lua"),
                          layout=dict(moved=0, keys={"ResKey_Action_1": "ResKey_Action_5"}))
            rule = replace(self.rule, old_hash=left["miz"], new_hash=right["miz"], change=change,
                           source=replace(self.rule.source, size=len(source), digest=left["sha256"]),
                           target=replace(self.rule.target, size=len(target), digest=right["sha256"]))
            plan = batch.prepare(rule, source, target, manual=True)
            changes = batch.ManualChanges()
            batch._review_or_build(plan, archive(player), review=True, manual=changes)
            self.assertEqual(changes, batch.ManualChanges())
            output = batch._review_or_build(plan, archive(player), review=False, manual=changes)
            with zipfile.ZipFile(io.BytesIO(output)) as z:
                refs = batch._parse(z.read(batch.RESOURCE), b"mapResource")
                self.assertEqual(refs["ResKey_Action_90"], filename)
                self.assertEqual(z.read(batch.ROOT + filename), b"v1.1")
                for n in ("sound.ogg", "extra.ogg", "My.lua", "unbound.lua"):
                    self.assertEqual(z.read(batch.ROOT+n), player[batch.ROOT+n].encode())
                if not insert:
                    self.assertEqual(z.read(batch.RESOURCE), player[batch.RESOURCE].encode())
                else:
                    self.assertEqual(refs["ResKey_Action_92"], "New.lua")
                    self.assertEqual(z.read(batch.ROOT+"New.lua"), b"new script")
                    doc = batch._parse(z.read("mission"))
                    self.assertEqual(doc["maxDictId"], 92)
                    self.assertEqual(doc["trigrules"][1]["actions"][2]["file"], "ResKey_Action_92")
                    self.assertIn("ResKey_Action_92", doc["trig"]["actions"][1])
                    self.assertNotIn(batch.ROOT+"Old.lua", z.namelist())
            if insert:
                # A preset can leave a bare counter and another field of the same name elsewhere.
                preset = player["mission"].replace('["maxDictId"]=91', 'maxDictId=91, localData={["maxDictId"]=12}')
                data = archive(dict(player, mission=preset))
                batch._review_or_build(plan, data, review=True, manual=batch.ManualChanges())
                with zipfile.ZipFile(io.BytesIO(batch.build_copy(plan, data))) as saved:
                    doc = batch._parse(saved.read("mission"))
                    self.assertEqual(doc["maxDictId"], 92)
                    self.assertEqual(doc["localData"]["maxDictId"], 12)
                for counter in ("-1", "true", "1.5"):
                    invalid = archive(dict(player, mission=preset.replace("maxDictId=91", f"maxDictId={counter}")))
                    with self.assertRaisesRegex(ValueError, "Invalid resource counter"):
                        batch.build_copy(plan, invalid)
            for bad in (dict(player, mission=player["mission"].replace("ResKey_Action_90", "ResKey_Action_1", 1)),
                        {**player, batch.RESOURCE: player[batch.RESOURCE].replace("My.lua", "Old.lua")},
                        {**player, batch.RESOURCE: player[batch.RESOURCE].replace("ResKey_Action_90", "ResKey_Action_99")}):
                with self.assertRaises((ValueError, KeyError)):
                    batch._review_or_build(plan, archive(bad), review=True, manual=batch.ManualChanges())

    def test_manual_batch_shares_identical_release_bytes_and_still_enforces_limit(self):
        first = batch.prepare(self.rule, self.source, self.target, manual=True)
        key = batch.ROOT + batch.MOOSE
        other = replace(first.rule, source=replace(first.rule.source, name="second.zip"))
        second = replace(first, rule=other, blobs={key: memoryview(first.blobs[key]).tobytes()})
        self.assertIsNot(first.blobs[key], second.blobs[key])
        limit = first.size + second.size - len(first.blobs[key])
        plans = {}
        with patch.object(batch, "MAX_PLANS", limit):
            batch._cache_plan(plans, first)
            changed = replace(second, blobs={key: bytes(len(first.blobs[key]))})
            with self.assertRaisesRegex(ValueError, "Select fewer maps"):
                batch._cache_plan(plans, changed)
            self.assertNotIn(other.source, plans)
            batch._cache_plan(plans, second)
        self.assertIs(plans[first.rule.source].blobs[key], plans[other.source].blobs[key])

    def test_v2_requires_matching_schema_and_unique_script_keys(self):
        release = replace(self.release, assets={**self.release.assets, batch.LAYOUT_MANIFEST: None})

        def parse(schema, keys):
            change = dict(self.row["change"], layout=dict(moved=1, keys=keys))
            raw = json.dumps(dict(schema=schema, release=release.tag,
                                  transitions=[dict(self.row, change=change)])).encode()
            return batch.catalog(raw, release)

        self.assertIn(("v1.0", "Syria Extended"), parse(2, {"ResKey_Action_1": "ResKey_Action_3"}))
        for schema, keys in [(1, {}), (2, {"unknown": "ResKey_Action_3"}),
                             (2, dict.fromkeys(BINDINGS, "ResKey_Action_3"))]:
            with self.assertRaises(ValueError):
                parse(schema, keys)

    def test_ground_movement_and_trigger_rekey_require_a_matching_plan(self):
        from plugins.foothold import missionlayout

        def layout(x, key, side="red"):
            truck = group("Truck", 3)
            truck.update(x=x, y=8)
            truck["units"][1].update(type="Truck", x=x, y=8)
            country = {"id": 2, "vehicle": {"group": {1: truck}}}
            return {"coalition": {"red": {"country": {1: country}}},
                    "coalitions": {side: {1: 2}}, "triggers": {"zones": {}},
                    "trig": {"actions": {1: key}}, "trigrules": {}}

        change = dict(planes=0, vehicles=0, zones=0, layout=dict(moved=0, keys={"ResKey_Action_1": "ResKey_Action_3"}))
        old = layout(2, "ResKey_Action_1")
        new = layout(12, "ResKey_Action_3")
        missionlayout.compare(old, new, change)
        for other in (layout(12, "ResKey_Action_4"), layout(12, "ResKey_Action_3", "blue"),
                      layout(2, "ResKey_Action_3")):
            with self.assertRaises(ValueError):
                missionlayout.compare(old, other, change)

    def test_local_jhmcs_survives_partial_and_full_coalition_updates(self):
        def aircraft(data, **props):
            raw = data["mission"]
            doc = batch._parse(raw if isinstance(raw, bytes) else raw.encode())
            plane = group("Client", 20)
            plane.update(x=10, y=20)
            plane["units"][1].update(type="F-16C_50", skill="Client", x=10, y=20, AddPropAircraft=props)
            country = {"id": 2, "plane": {"group": {1: plane}}}
            doc["coalition"]["blue"] = {"country": {1: country}}
            doc["coalitions"] = {"blue": {1: 2}}
            return dict(data, mission="mission=" + table(doc))

        for layout in (False, True):
            make = layout_entries if layout else entries
            change = self.rule.change
            if layout:
                change = dict(change, planes=0, vehicles=0, layout=dict(moved=0, keys={}))
            for authored in ({}, {"AllowJHMCS": True}):
                source = aircraft(make("v1.0"), PilotGender=1, **authored)
                target = aircraft(make("v1.1", True), PilotGender=1, **authored)
                old, left = package("v1.0", source)
                new, right = package("v1.1", target)
                rule = replace(self.rule, change=change, old_hash=left["miz"], new_hash=right["miz"],
                               source=replace(self.rule.source, size=len(old), digest=left["sha256"]),
                               target=replace(self.rule.target, size=len(new), digest=right["sha256"]))
                plan = batch.prepare(rule, old, new)
                for flag in (True, False, 1, "true", None):
                    props = {} if flag is None else {"AllowJHMCS": flag}
                    local = archive(aircraft(source, PilotGender=1, **props))
                    if (authored and flag is not True) or (flag is not None and type(flag) is not bool):
                        with self.assertRaises(ValueError):
                            batch.build_copy(plan, local)
                        continue
                    self.assertIsNone(batch.build_copy(plan, local, review=True))
                    with zipfile.ZipFile(io.BytesIO(batch.build_copy(plan, local))) as result:
                        doc = batch._parse(result.read("mission"))
                        unit = doc["coalition"]["blue"]["country"][1]["plane"]["group"][1]["units"][1]
                        self.assertEqual(unit["AddPropAircraft"], dict(PilotGender=1, **props))
                for invalid in (dict(PilotGender="other"), dict(NewOption={}), {"VoiceCallsignLabel": "changed"}):
                    props = dict(PilotGender=1, AllowJHMCS=True)
                    props.update(invalid)
                    with self.assertRaises(ValueError):
                        batch.build_copy(plan, archive(aircraft(source, **props)), review=True)

                props = dict(PilotGender=2, AllowJHMCS=True)
                local = archive(aircraft(source, **props))
                _, _, labels, count, ai = batch._review_or_build(plan, local, review=True)
                self.assertEqual((labels, count, ai), (("Aircraft options",), 1, 0))
                with zipfile.ZipFile(io.BytesIO(batch.build_copy(plan, local, keep_aircraft=labels))) as result:
                    unit = dict(batch._aircraft_units(batch._parse(result.read("mission"))))[21]
                    self.assertEqual(unit["AddPropAircraft"], props)

                props = dict(PilotGender=1, AllowJHMCS=True, NewOption=False, OtherOption=True)
                local = archive(aircraft(source, **props))
                _, _, settings, count, ai = batch._review_or_build(plan, local, review=True)
                self.assertEqual((count, ai), (0, 0))
                self.assertEqual(settings, ("NewOption = false", "OtherOption = true"))
                for approval in ((), settings[:1], ("NewOption = true", settings[1])):
                    with self.assertRaisesRegex(ValueError, "Confirm the new aircraft settings"):
                        batch.build_copy(plan, local, keep_aircraft=approval)
                with zipfile.ZipFile(io.BytesIO(batch.build_copy(plan, local, keep_aircraft=settings))) as result:
                    doc = batch._parse(result.read("mission"))
                    unit = doc["coalition"]["blue"]["country"][1]["plane"]["group"][1]["units"][1]
                    self.assertEqual(unit["AddPropAircraft"], props)

    def test_aircraft_customizations_follow_the_unit_across_layout_updates(self):
        def aircraft(data, *, kind="plane", skill="Client", skin="Stock", country=2, **changes):
            raw = data["mission"]
            doc = batch._parse(raw if isinstance(raw, bytes) else raw.encode())
            g = group("Flight", 20)
            g.update(x=10, y=20, route={"points": {1: dict(x=10, y=20, type="Turning Point")}})
            u = g["units"][1]
            u.update(type="Client type", skill=skill, x=10, y=20, AddPropAircraft={},
                     payload=dict(fuel=100, chaff=30, flare=10, gun=100, pylons={}, restricted={1: "keep"}))
            if skin is not None:
                u["livery_id"] = skin
            u.update(changes)
            doc["coalition"]["blue"] = {"country": {1: {"id": country, kind: {"group": {1: g}}}}}
            doc["coalitions"] = {"blue": {1: 2, 2: 4}}
            return dict(data, mission="mission=" + table(doc))

        for layout, kind, skill in [(False, "plane", "Client"), (True, "plane", "Client"),
                                    (True, "helicopter", "Player"), (True, "plane", "High")]:
            make = layout_entries if layout else entries
            args = dict(kind=kind, skill=skill)
            source = aircraft(make("v1.0"), **args)
            incoming = None if layout and kind == "helicopter" else "New" if layout else "Stock"
            target = aircraft(make("v1.1", True), **args, skin=incoming, country=4 if layout else 2)
            old, left = package("v1.0", source)
            new, right = package("v1.1", target)
            change = self.rule.change
            if layout:
                change = dict(change, planes=0, vehicles=0, layout=dict(moved=1, keys={}))
            rule = replace(self.rule, change=change, old_hash=left["miz"], new_hash=right["miz"],
                           source=replace(self.rule.source, size=len(old), digest=left["sha256"]),
                           target=replace(self.rule.target, size=len(new), digest=right["sha256"]))
            plan = batch.prepare(rule, old, new)

            def read(data):
                with zipfile.ZipFile(io.BytesIO(data)) as result:
                    doc = batch._parse(result.read("mission"))
                    country = doc["coalition"]["blue"]["country"][1]
                    self.assertEqual(country["id"], 4 if layout else 2)
                    return country[kind]["group"][1]["units"][1]

            # Use the same approval for individual DCS station, callsign and IFF fields.
            props = dict(STN_L16="02632", VoiceCallsignLabel="UI", VoiceCallsignNumber="31",
                         TN_IDM_LB="3", OwnshipCallSign="G-3", IFFMode2Code="auto",
                         IffMode2Digit1=1, IffMode2Digit2=3, IffMode2Digit3=2, IffMode2Digit4=3)
            manual = batch.ManualChanges()
            local = archive(aircraft(source, **args, AddPropAircraft=props))
            _, _, labels, count, ai = batch._review_or_build(plan, local, review=True, manual=manual)
            self.assertEqual(labels, ("Datalink station numbers", "Aircraft callsigns", "IFF Mode 2"))
            self.assertEqual((count, ai), (1, int(skill == "High")))
            with self.assertRaisesRegex(ValueError, "Confirm the new aircraft settings"):
                batch._review_or_build(plan, local, review=False, manual=manual)
            with self.assertRaises(ValueError):
                batch.build_copy(plan, local, keep_aircraft=labels)
            saved = batch._review_or_build(plan, local, review=False, manual=manual, keep_aircraft=labels)
            self.assertEqual(read(saved)["AddPropAircraft"], props)
            for bad in [dict(STN_L16=True), dict(IffMode2Digit1=8), dict(IffMode2Digit1=False),
                        dict(IFFMode2Code="8899"), dict(VoiceCallsignLabel={}), dict(VoiceCallsignNumber=42),
                        dict(TN_IDM_LB="3\n"), dict(STN_L16_other="00160"), dict(RadioFrequency=123),
                        dict(PersistentAircraftKey="other"), dict(IffMode4=True)]:
                invalid = archive(aircraft(source, **args, AddPropAircraft={**props, **bad}))
                with self.assertRaises(ValueError):
                    batch._review_or_build(plan, invalid, review=True, manual=manual)

            loadout = dict(fuel="82.5", chaff=11, flare=5, gun=60, ammo_type=1,
                           pylons={1: dict(CLSID="Test", settings={"mode": 2})}, restricted={1: "keep"})
            for invalid in [dict(type="Other"), dict(x=91), dict(unitId=104), dict(name="Other"),
                            dict(Radio={1: 150}), dict(datalinks={}), dict(callsign=4), dict(onboard_num=7),
                            dict(hardpoint_racks=1), dict(AddPropAircraft={"STN_L16": "12345"}),
                            dict(AddPropAircraft={"ADF_NEAR_Frequency": 123}), dict(AddPropAircraft={"Mode": {}}),
                            dict(payload=dict(loadout, restricted={})), dict(payload=dict(loadout, fuel=True)),
                            dict(payload=dict(loadout, pylons={1: {"unknown": "invalid"}})), dict(skin=12)]:
                with self.assertRaises(ValueError):
                    batch.build_copy(plan, archive(aircraft(source, **args, **invalid)), review=True)
            for skin in ('Local "blue"', None, incoming):
                local = archive(aircraft(source, **args, skin=skin, payload=loadout,
                                         AddPropAircraft={"AllowJHMCS": True, "NewOption": False}))
                _, _, settings, count, ai = batch._review_or_build(plan, local, review=True)
                self.assertEqual((count, ai), (1, int(skill == "High")))
                expected = {"Fuel and countermeasures", "Weapon loadouts", "NewOption = false"}
                if skin != "Stock":
                    expected.add("Custom liveries")
                self.assertEqual(set(settings), expected)
                for approval in ((), settings[:-1]):
                    with self.assertRaisesRegex(ValueError, "Confirm the new aircraft settings"):
                        batch.build_copy(plan, local, keep_aircraft=approval)
                unit = read(batch.build_copy(plan, local, keep_aircraft=settings))
                self.assertEqual(unit.get("livery_id"), json.dumps(skin)[1:-1] if skin is not None else None)
                self.assertEqual(unit["payload"], loadout)
                self.assertEqual(unit["AddPropAircraft"], {"AllowJHMCS": True, "NewOption": False})
            options = {"HelmetMountedDevice": 2, "Remove doors": False, "Paint": "blue"}
            local = archive(aircraft(source, **args, onboard_num="010", hardpoint_racks=True, AddPropAircraft=options))
            _, _, details, count, ai = batch._review_or_build(plan, local, review=True)
            self.assertEqual((count, ai), (1, int(skill == "High")))
            self.assertEqual(set(details), {"Onboard numbers", "Weapon loadouts", "Aircraft options", "Remove doors = false"})
            with self.assertRaises(ValueError):
                batch.build_copy(plan, local)
            approved = read(batch.build_copy(plan, local, keep_aircraft=details))
            self.assertEqual(approved["onboard_num"], "010")
            self.assertEqual(approved["AddPropAircraft"], options)
            self.assertTrue(approved["hardpoint_racks"])
            self.assertEqual(approved.get("livery_id"), incoming)
            # Neither the custom payload nor the chosen livery leaks into the next copy.
            stock = read(batch.build_copy(plan, archive(source)))
            self.assertEqual(stock.get("livery_id"), incoming)
            self.assertEqual(stock["payload"]["fuel"], 100)

    def test_layout_keeps_the_local_warehouse_and_still_checks_the_mission(self):
        source = layout_entries("v1.0")
        target = layout_entries("v1.1", True)
        old, left = package("v1.0", source)
        new, right = package("v1.1", target)
        change = dict(self.row["change"], planes=0, vehicles=0, layout=dict(moved=0, keys={}))
        rule = replace(self.rule, change=change, source=replace(self.rule.source, size=len(old), digest=left["sha256"]),
                       target=replace(self.rule.target, size=len(new), digest=right["sha256"]),
                       old_hash=left["miz"], new_hash=right["miz"])
        plan = batch.prepare(rule, old, new)
        self.assertNotIn("warehouses", plan.blobs)
        original = source["warehouses"]
        custom = original.replace("RED", "BLUE").replace("100", "99").replace("true", "false")
        for value in (original, custom, b"local warehouse data", None):
            data = dict(source, warehouses=value)
            if value is None:
                del data["warehouses"]
            local = archive(data)
            self.assertIsNone(batch.build_copy(plan, local, review=True))
            with zipfile.ZipFile(io.BytesIO(batch.build_copy(plan, local))) as result:
                if value is None:
                    self.assertNotIn("warehouses", result.namelist())
                else:
                    self.assertEqual(result.read("warehouses"), value if isinstance(value, bytes) else value.encode())
                self.assertEqual(result.read("mission"), target["mission"].encode())
        invalid = source["mission"].replace('["Day"]=1', '["Day"]=0')
        for review in (True, False):
            with self.assertRaisesRegex(ValueError, "Invalid mission date"):
                batch.build_copy(plan, archive(dict(source, mission=invalid, warehouses=custom)), review=review)

    def test_warehouse_links_across_locations_and_formats(self):
        from plugins.foothold import missionlayout

        aircraft = b'\n\t\t\t["aircrafts"] = \n\t\t\t{helicopters={UH={linkDynTempl=7}}' + b'\n\t\t\t},'
        raw = b'warehouses={airports={{' + aircraft + b'}},warehouses={{' + aircraft.replace(b"=7", b"=8") + b'}}}'
        for data in (raw, raw.replace(b'["aircrafts"]', b'aircrafts')):
            self.assertEqual(missionlayout.warehouse_links(data), {(7, "UH"), (8, "UH")})
        for invalid in (b"", raw.replace(b"=7", b"=-7"), raw.replace(b"=7", b"=true")):
            with self.assertRaises(ValueError):
                missionlayout.warehouse_links(invalid)
        group = dict(groupId=7, units={1: dict(type="UH")})
        country = dict(helicopter=dict(group={1: group}))
        doc = dict(coalition=dict(blue=dict(country={1: country})))
        missionlayout.check_warehouse_links(doc, {(7, "UH")})
        country["vehicle"] = country.pop("helicopter")
        with self.assertRaisesRegex(ValueError, "UH in group 7"):
            missionlayout.check_warehouse_links(doc, {(7, "UH")})

    def test_release_warehouses_require_matching_aircraft_in_the_updated_copy(self):
        local = archive(dict(self.old, warehouses=b"local"))
        for gid, kind in ((5, "F-16"), (1, "F-16"), (5, "F-18"), (0, "F-18")):
            with self.subTest(group=gid, aircraft=kind):
                data = entries("v1.1", True)
                data["mission"] = data["mission"].replace(b'["unitId"]=6,', b'["unitId"]=6,["type"]="F-16",')
                planes = {kind: dict(linkDynTempl=gid)}
                stock = dict(airports={1: dict(aircrafts=dict(planes=planes))}, warehouses={})
                data["warehouses"] = "warehouses=" + table(stock)
                target, right = package("v1.1", data)
                rule = replace(self.rule, new_hash=right["miz"],
                               target=replace(self.rule.target, size=len(target), digest=right["sha256"]))
                plan = batch.prepare(rule, self.source, target, use_release_warehouses=True)
                if gid and (gid, kind) != (5, "F-16"):
                    for review in (True, False):
                        with self.assertRaisesRegex(ValueError, "aircraft"):
                            batch.build_copy(plan, local, review=review)
                else:
                    self.assertIsNone(batch.build_copy(plan, local, review=True))
                    with zipfile.ZipFile(io.BytesIO(batch.build_copy(plan, local))) as copy:
                        self.assertEqual(copy.read("warehouses"), data["warehouses"].encode())
        with self.assertRaisesRegex(ValueError, "warehouses"):
            batch.prepare(self.rule, self.source, self.target, use_release_warehouses=True)

    def test_layout_changes_and_local_waypoints_across_copy_levels(self):
        from plugins.foothold.missionwaypoints import WaypointReviewError

        left, right = layout_entries("v1.0"), layout_entries("v1.1", True)
        source = batch._parse(left["mission"].encode())
        source["trig"]["actions"] = {1: 'a_do_script_file(getValueResourceByKey("ResKey_Action_1"));'}
        source["trigrules"][1] = dict(actions={1: dict(predicate="a_do_script_file", file="ResKey_Action_1")},
                                     rules={})
        unit = dict(name="Launcher", unitId=10, x=0, y=0, type="Launcher", skill="High")
        group = dict(name="SAM", groupId=100, x=0, y=0, lateActivation=True, units={1: unit},
                     route=dict(points={1: dict(x=0, y=0, type="Turning Point", action="Off Road")}))
        source.update(theatre="Syria", coalitions={"red": {1: 0, 2: 81}},
                      coalition={"red": {"country": {1: dict(id=0, vehicle=dict(group={1: group}))}}})
        source["triggers"]["zones"][2] = dict(zoneId=2, name="Keep", type=0, x=1, y=4, radius=30)

        def sam(doc):
            return next(g for country in doc["coalition"]["red"]["country"].values()
                        for g in country["vehicle"]["group"].values() if g["groupId"] == 100)

        target = copy.deepcopy(source)
        country = target["coalition"]["red"]["country"][1]
        country.update(id=81, name="CJTF Red")
        # A stock unit ID can also be the ID of an unrelated new group and vice versa.
        country["vehicle"]["group"][2] = dict(group, groupId=10, name="Red SAM HQ-7",
                                               units={1: dict(unit, name="HQ-7", unitId=100)})
        target["triggers"]["zones"] = {1: target["triggers"]["zones"][2]}
        sam(target)["route"]["points"][1].update(action="Custom", formation_template="Spread")
        sam(target)["units"][2] = dict(unit, name="Radar", unitId=20)
        target["customFormations"] = {1: dict(name="Spread", positions={1: dict(x=4, y=5, heading=0)})}
        left["mission"], right["mission"] = "mission=" + table(source), "mission=" + table(target)
        a, old = package("v1.0", left)
        b, new = package("v1.1", right)
        change = dict(self.row["change"], planes=0, vehicles=2, zones=1, layout=dict(moved=1, keys={}))
        rule = replace(self.rule, change=change, source=replace(self.rule.source, size=len(a), digest=old["sha256"]),
                       target=replace(self.rule.target, size=len(b), digest=new["sha256"]),
                       old_hash=old["miz"], new_hash=new["miz"])
        with self.assertRaises(ValueError):
            batch.prepare(rule, a, b)
        plan = batch.prepare(rule, a, b, manual=True)

        def update(doc):
            data = archive(dict(left, mission="mission=" + table(doc)))
            consent = batch.ManualChanges()
            batch._review_or_build(plan, data, review=True, manual=consent)
            if consent.custom:
                with self.assertRaises(ValueError):
                    batch._review_or_build(plan, data, review=False, manual=batch.ManualChanges())
            result = batch._review_or_build(plan, data, review=False, manual=consent)
            with zipfile.ZipFile(io.BytesIO(result)) as saved:
                self.assertEqual(saved.read("warehouses"), left["warehouses"].encode())
                return batch._parse(saved.read("mission")), consent

        updated, approval = update(source)
        self.assertFalse(approval.custom)
        self.assertEqual(approval.waypoints, 1)
        self.assertEqual(sam(updated), sam(target))
        self.assertEqual(updated["triggers"], target["triggers"])
        self.assertEqual(updated["customFormations"], target["customFormations"])
        local = copy.deepcopy(source)
        local["triggers"]["zones"][1]["radius"] = 44
        updated, approval = update(local)
        self.assertIn("Base", approval.custom)
        self.assertEqual(updated["triggers"], local["triggers"])
        self.assertEqual(sam(updated), sam(target))
        local = copy.deepcopy(source)
        sam(local)["route"]["points"][1]["speed"] = 27
        updated, approval = update(local)
        self.assertTrue(approval.custom)
        self.assertEqual(sam(updated)["units"], sam(target)["units"])
        moved = next(c for c in updated["coalition"]["red"]["country"].values() if c["id"] == 81)
        self.assertEqual({g["groupId"] for g in moved["vehicle"]["group"].values()}, {100, 10})
        self.assertEqual(moved["vehicle"]["group"][2]["units"][1]["unitId"], 100)
        self.assertEqual(sam(updated)["route"]["points"][1]["speed"], 27)
        self.assertEqual(sam(updated)["route"]["points"][1]["formation_template"], "Spread")
        self.assertEqual(updated["triggers"], target["triggers"])
        sam(local)["route"]["points"][1]["action"] = "On Road"
        with self.assertRaises(WaypointReviewError):
            update(local)
        replaced = copy.deepcopy(source)
        sam(replaced)["units"][1]["unitId"] = 777
        with self.assertRaises(WaypointReviewError):
            update(replaced)

        local = copy.deepcopy(source)
        units = sam(local)["units"]
        units[1]["heading"] = 0.12345
        units[2] = dict(unit, name="Local truck", unitId=82)
        updated, approval = update(local)
        self.assertTrue(approval.custom)
        self.assertEqual(sam(updated)["units"], {**units, 3: sam(target)["units"][2]})
        units[2] = sam(target)["units"][2]
        self.assertEqual(sam(update(local)[0])["units"], units)
        units[2] = dict(unit, name="Conflicting truck", unitId=20)
        with self.assertRaises(ValueError):
            update(local)

    def test_follow_up_after_template_id_collision(self):
        source = batch._parse(layout_entries("v1.0")["mission"].encode())
        source.update(theatre="Syria", coalitions={"red": {1: 81}},
                      coalition={"red": {"country": {1: dict(id=81, vehicle=dict(group={}))}}})

        def groups(doc):
            return doc["coalition"]["red"]["country"][1]["vehicle"]["group"]

        def data(version, doc):
            return dict(layout_entries(version), mission="mission=" + table(doc))

        def plan(start, finish, before, after, vehicles, zones):
            a, old = package(start, data(start, before))
            b, new = package(finish, data(finish, after))
            change = dict(self.rule.change, planes=0, vehicles=vehicles, zones=zones,
                          moose="", layout=dict(moved=0, keys={}))
            rule = replace(self.rule, old=start, new=finish, change=change, old_hash=old["miz"], new_hash=new["miz"],
                           source=replace(self.rule.source, size=len(a), digest=old["sha256"]),
                           target=replace(self.rule.target, size=len(b), digest=new["sha256"]))
            return batch.prepare(rule, a, b, manual=True)

        def update(p, miz):
            consent = batch.ManualChanges()
            batch._review_or_build(p, miz, review=True, manual=consent)
            self.assertTrue(consent.custom)
            result = batch._review_or_build(p, miz, review=False, manual=consent)
            with zipfile.ZipFile(io.BytesIO(result)) as saved:
                return result, batch._parse(saved.read("mission"))

        target = copy.deepcopy(source)
        unit = dict(name="Radar", unitId=20, type="Radar", x=1, y=2, skill="High")
        radar = dict(name="Red SAM HQ-7", groupId=10, x=1, y=2, lateActivation=True, units={1: unit},
                     route=dict(points={1: dict(x=1, y=2, type="Turning Point", action="Off Road")}))
        groups(target)[1] = radar
        first = plan("v1.0", "v1.1", source, target, 1, 0)
        local = copy.deepcopy(source)
        groups(local)[1] = dict(radar, name="Local", units={1: dict(unit, name="Truck", type="Truck")})
        result, saved = update(first, archive(data("v1.0", local)))
        template = groups(saved)[2]
        self.assertGreater(template["groupId"], 20)
        self.assertGreater(template["units"][1]["unitId"], 20)
        following = copy.deepcopy(target)
        following["triggers"]["zones"][1]["radius"] = 22
        second = plan("v1.1", "v1.2", target, following, 0, 1)
        _, updated = update(second, result)
        self.assertEqual(groups(saved), groups(updated))
        self.assertEqual(updated["triggers"], following["triggers"])
        groups(following)[1]["route"]["points"][1]["action"] = "On Road"
        groups(following)[1]["units"][2] = dict(unit, name="Launcher", unitId=30)
        _, updated = update(plan("v1.1", "v1.2", target, following, 1, 1), result)
        self.assertEqual(groups(updated)[1], groups(local)[1])
        self.assertEqual(groups(updated)[2]["groupId"], template["groupId"])
        self.assertEqual(groups(updated)[2]["units"][1], template["units"][1])
        self.assertEqual(groups(updated)[2]["units"][2]["unitId"], 30)
        self.assertEqual(groups(updated)[2]["route"]["points"][1]["action"], "On Road")
        template["units"][1]["type"] = "Different"
        with self.assertRaises(ValueError):
            update(second, archive(data("v1.1", saved)))

    def test_circular_zone_sizes_ignore_failure_settings(self):
        from plugins.foothold import missionlayout

        def mission_with(zone, faults):
            return dict(coalition={}, coalitions={}, triggers={"zones": {1: zone}},
                        trig={}, trigrules={}, failures=faults)

        zone = dict(name="Base", zoneId=9, type=0, x=1, y=2, radius=5)
        faults = {"Original": dict(enable=False, prob=100)}
        old = mission_with(zone, faults)
        change = dict(planes=0, vehicles=0, zones=1, layout=dict(moved=0, keys={}))
        disabled = dict(faults, Extra=dict(id="Extra", enable=False, hidden=True))
        larger = dict(zone, radius=15.5)
        missionlayout.compare(old, mission_with(larger, faults), change)
        missionlayout.compare(old, mission_with(dict(zone, x=3, radius=2), disabled), change)
        missionlayout.compare(old, mission_with(zone, disabled), dict(change, zones=0))
        for prop in (dict(radius=0), dict(radius=-1), dict(radius=True), dict(radius="15"),
                     dict(name="Other"), dict(zoneId=13), dict(color="blue")):
            with self.subTest(prop=prop), self.assertRaises(ValueError):
                missionlayout.compare(old, mission_with(dict(larger, **prop), disabled), change)
        for settings in ({}, {"Original": dict(enable=False, prob=10)}, dict(faults, Extra=dict(enable=True)),
                    dict(faults, Extra=dict(enable=0)), dict(faults, Extra=dict(enable=False, id="Original")),
                    dict(faults, Extra={})):
            with self.subTest(failures=settings):
                missionlayout.compare(old, mission_with(larger, settings), change)
        with self.assertRaises(ValueError):
            missionlayout.compare(old, mission_with(larger, disabled), dict(change, zones=2))

    def test_retired_ships_keep_unrelated_stock_and_locally_modified_ships(self):
        from plugins.foothold import missionlayout

        def ship(name, uid):
            item = group(name, uid)
            item.update(x=10, y=20, route=dict(points={1: dict(x=10, y=20)}))
            item["units"][1].update(type="Ship", x=10, y=20)
            return item

        left, right = layout_entries("v1.0"), layout_entries("v1.1", True)
        source = batch._parse(left["mission"].encode())
        source["trig"]["actions"] = {1: 'a_do_script_file(getValueResourceByKey("ResKey_Action_1"));'}
        source["trigrules"][1] = dict(actions={1: dict(predicate="a_do_script_file", file="ResKey_Action_1")},
                                     rules={})
        fleet = {1: ship("Carrier", 10), 2: ship("Escort", 20), 3: ship("Transport", 30)}
        source.update(theatre="Syria", coalitions={"blue": {1: 80}},
                      coalition={"blue": {"country": {1: dict(id=80, ship=dict(group=fleet))}}})
        target = copy.deepcopy(source)
        ships = target["coalition"]["blue"]["country"][1]["ship"]["group"]
        del ships[2], ships[3]
        ships[1]["route"]["points"][1]["y"] = 80
        left["mission"], right["mission"] = "mission=" + table(source), "mission=" + table(target)
        stock = dict(airports={21: dict(fuel=10)}, warehouses={k: dict(fuel=k) for k in (11, 21, 31)})
        left["warehouses"] = "warehouses=" + table(stock)
        right["warehouses"] = "warehouses=" + table(dict(airports={}, warehouses={11: dict(fuel=999)}))
        a, old = package("v1.0", left)
        b, new = package("v1.1", right)
        change = dict(self.row["change"], planes=0, vehicles=0, zones=0, layout=dict(moved=0, keys={}))
        rule = replace(self.rule, change=change, source=replace(self.rule.source, size=len(a), digest=old["sha256"]),
                       target=replace(self.rule.target, size=len(b), digest=new["sha256"]),
                       old_hash=old["miz"], new_hash=new["miz"])
        plan = batch.prepare(rule, a, b, manual=True)
        self.assertEqual(plan.retired_units, {21, 31})
        incoming = batch.prepare(rule, a, b, manual=True, use_release_warehouses=True)
        with zipfile.ZipFile(io.BytesIO(batch.build_copy(incoming, archive(left)))) as saved:
            self.assertEqual(saved.read("warehouses"), right["warehouses"].encode())
        # A removal or a route edit is sufficient on its own, without a country transfer.
        point = ships[1]["route"]["points"][1]
        point["y"] = 20
        missionlayout.compare(source, target, change)
        point["y"] = 80
        ships.update({2: fleet[2], 3: fleet[3]})
        missionlayout.compare(source, target, change)
        point["command"] = "unexpected"
        with self.assertRaises(ValueError):
            missionlayout.compare(source, target, change)
        del point["command"], ships[2], ships[3]
        for modified in (False, True):
            if modified:
                fleet[2]["units"][1]["heading"] = 1
            data = archive(dict(left, mission="mission=" + table(source)))
            approval = batch.ManualChanges()
            batch._review_or_build(plan, data, review=True, manual=approval)
            self.assertEqual(bool(approval.custom), modified)
            result = batch._review_or_build(plan, data, review=False, manual=approval)
            with zipfile.ZipFile(io.BytesIO(result)) as saved:
                final = batch._parse(saved.read("mission"))["coalition"]["blue"]["country"][1]["ship"]["group"]
                self.assertEqual(list(final.values()), [ships[1], fleet[2]] if modified else [ships[1]])
                actual = batch._parse(saved.read("warehouses"), b"warehouses")
                self.assertEqual(actual["airports"], stock["airports"])
                self.assertEqual(actual["warehouses"], {k: stock["warehouses"][k] for k in ([11, 21] if modified else [11])})
        ships[1]["units"][1]["linkUnit"] = 21
        with self.assertRaises(ValueError):
            missionlayout.compare(source, target, change)
        del ships[1]["units"][1]["linkUnit"]
        fleet[2]["units"][1]["skill"] = "Client"
        with self.assertRaises(ValueError):
            missionlayout.compare(source, target, change)

    def test_layout_checks_apply_by_structure_and_reject_unrelated_edits(self):
        from copy import deepcopy
        from plugins.foothold import missionlayout

        def row(name, uid, kind):
            item = group(name, uid)
            item.update(x=10, y=20, tasks={}, hidden=True)
            item["units"][1].update(type=kind, x=10, y=20)
            item["route"] = {"points": {1: dict(x=10, y=20, speed=0, task={"params": {"tasks": {}}})}}
            return item

        ship = row("Fleet", 100, "Carrier")
        ship["tasks"][1] = dict(id="ActivateACLS", params={"unitId": 981})
        parked = row("Client slot", 120, "Fighter")
        parked["units"][1].update(skill="Client", alt=0, hardpoint_racks=True)
        point = parked["route"]["points"][1]
        point.update(type="TakeOffParking", alt=0)
        tasks = point["task"]["params"]["tasks"]
        tasks[1] = dict(auto=True, enabled=True, number=1, id="WrappedAction",
                        params={"action": {"id": "EPLRS", "params": {"groupId": 4}}})
        vehicles = {1: row("RED SAM", 150, "Radar"), 2: row("Red SAM Long", 170, "Radar")}
        country = dict(id=9, ship={"group": {1: ship}}, plane={"group": {1: parked}}, vehicle={"group": vehicles})
        old = dict(coalition={"red": {"country": {1: country}}}, coalitions={"red": {1: 9}},
                   triggers={"zones": {}}, trig={}, trigrules={})
        new = deepcopy(old)
        new["coalitions"]["red"][1] = 15
        next_country = new["coalition"]["red"]["country"][1]
        next_country["id"] = 15
        del next_country["vehicle"]["group"][1]
        slot = next_country["plane"]["group"][1]
        unit = slot["units"][1]
        point = slot["route"]["points"][1]
        del unit["hardpoint_racks"]
        unit["alt"] = point["alt"] = 52
        action = {"id": "Option", "params": {"name": 9, "value": True}}
        point["task"]["params"]["tasks"][2] = dict(auto=True, enabled=True, number=2, id="WrappedAction",
                                                  params={"action": action})
        change = dict(planes=0, vehicles=0, zones=0, layout=dict(moved=3, keys={}))
        missionlayout.compare(old, new, change)
        for obj, key, value in (
            (ship["tasks"][1]["params"], "unitId", 982), (action, "id", "Script"),
            (unit, "alt", 99), (unit, "type", "Different"), (unit, "skill", "High"),
            (vehicles[1], "hidden", False), (vehicles[1], "lateActivation", False),
            (vehicles[1]["units"][1], "type", "Truck"), (vehicles[1]["units"][1], "skill", "Client"),
            (vehicles[1]["units"][1], "unitId", 981), (vehicles[1]["route"]["points"][1], "speed", 20),
        ):
            with self.subTest(key=key, value=value):
                original = obj[key]
                obj[key] = value
                with self.assertRaises(ValueError):
                    missionlayout.compare(old, new, change)
                obj[key] = original

    def test_preserve_briefing_image_and_reject_script_collision(self):
        plan = batch.prepare(self.rule, self.source, self.target)
        refs = {**BINDINGS, "ResKey_ImageBriefing_3": "QR.png"}
        local = {**self.old, batch.RESOURCE: "mapResource=" + table(refs), batch.ROOT + "QR.png": b"custom"}
        with zipfile.ZipFile(io.BytesIO(batch.build_copy(plan, archive(local)))) as f:
            self.assertEqual(f.read(batch.ROOT + "QR.png"), b"custom")
            self.assertEqual(batch._parse(f.read(batch.RESOURCE), b"mapResource"),
                             dict(refs, ResKey_Action_1=batch.MOOSE))
        refs["ResKey_Action_4"] = OLD
        local[batch.RESOURCE] = "mapResource=" + table(refs)
        with self.assertRaises(ValueError):
            batch.build_copy(plan, archive(local), review=True)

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

    def test_formation_order_after_a_previous_update(self):
        p = dict(x=1, y=2, heading=3)
        q = dict(x=4, y=5, heading=6)
        first = dict(name="SA-6", positions={1: p, 2: q})
        second = dict(name="HQ-7", positions={1: q})
        release = dict(coalition={}, customFormations={1: first, 2: second})
        local = dict(release, customFormations={1: second, 2: first})
        for statics in (None, {}):
            with self.subTest(statics=statics):
                expected = batch._protected(release, statics)
                self.assertEqual(expected, batch._protected(local, statics))
                self.assertIs(local["customFormations"][1], second)
                for changed in (dict(first, name="Other"), dict(first, positions={1: q, 2: p}),
                                dict(first, positions={1: dict(p, heading=0), 2: q})):
                    edited = dict(local, customFormations={1: second, 2: changed})
                    self.assertNotEqual(expected, batch._protected(edited, statics))
                with self.assertRaisesRegex(ValueError, "duplicate custom formation"):
                    batch._protected(dict(local, customFormations={1: first, 2: first}), statics)

    def test_manual_layout_config_preservation_without_waypoints(self):
        name = batch.ROOT + CONFIG
        left, right = layout_entries("v1.0"), layout_entries("v1.1", True)
        right[batch.RESOURCE] = left[batch.RESOURCE]
        right[batch.ROOT + OLD] = right.pop(batch.ROOT + batch.MOOSE)
        source, old = package("v1.0", left)
        change = dict(self.rule.change, planes=0, vehicles=0, moose="", layout=dict(moved=0, keys={}))
        player = left[name].replace("PvP = false", "PvP = true").replace("\n", "\r\n") + "-- local notes\r\n"
        local = archive({**left, name: player})
        for changed in (False, True):
            with self.subTest(changed=changed):
                incoming = right[name] + ("NewOption = true\n" if changed else "")
                target, new = package("v1.1", {**right, name: incoming})
                rule = replace(self.rule, change=change, old_hash=old["miz"], new_hash=new["miz"],
                               source=replace(self.rule.source, size=len(source), digest=old["sha256"]),
                               target=replace(self.rule.target, size=len(target), digest=new["sha256"]))
                plan = batch.prepare(rule, source, target, manual=True)
                self.assertIsNone(plan.waypoint_merge)
                consent = batch.ManualChanges()
                review = batch._review_or_build(plan, local, review=True, manual=consent)
                self.assertEqual(review[1], 1 if changed else None)
                if changed:
                    with self.assertRaisesRegex(ValueError, "Confirm replacement"):
                        batch._review_or_build(plan, local, review=False, manual=consent)
                result = batch._review_or_build(plan, local, review=False, manual=consent, replace_embedded=changed)
                with zipfile.ZipFile(io.BytesIO(result)) as saved:
                    expected = incoming if changed else player.replace("v1.0", "v1.1", 2)
                    self.assertEqual(saved.read(name), expected.encode())
                    self.assertEqual(saved.read("mission"), right["mission"].encode())
                with self.assertRaisesRegex(ValueError, "Confirm replacement"):
                    batch.build_copy(batch.prepare(rule, source, target), local)
                bom = archive({**left, name: "\ufeff" + player})
                self.assertEqual(batch._review_or_build(plan, bom, review=True, manual=consent)[1],
                                 1 if changed else None)
                if not changed:
                    result = batch._review_or_build(plan, bom, review=False, manual=consent)
                    with zipfile.ZipFile(io.BytesIO(result)) as saved:
                        self.assertEqual(saved.read(name), expected.encode())
                    broken = archive({**left, name: player + "Broken = ("})
                    for review in (True, False):
                        with self.assertRaises(ValueError):
                            batch._review_or_build(plan, broken, review=review, manual=consent)

    def test_embedded_config_consent_is_limited_to_the_new_config(self):
        plan = batch.prepare(self.rule, self.source, self.target)
        name = batch.ROOT + CONFIG
        local = {**self.old, name: self.old[name] + "-- personal notes\n"}
        self.assertEqual(batch._review_or_build(plan, archive(local), review=True), ((), 0, (), 0, 0))
        with self.assertRaisesRegex(ValueError, "Confirm replacement"):
            batch.build_copy(plan, archive(local))
        result = batch.build_copy(plan, archive(local), replace_embedded=True)
        with zipfile.ZipFile(io.BytesIO(result)) as copy:
            self.assertEqual(copy.read(name), entries("v1.1", True)[name].encode())
        for field in ("Foothold release", "Foothold mission version", "Foothold map"):
            with self.assertRaisesRegex(ValueError, "identity"):
                batch.build_copy(plan, archive({**local, name: local[name].replace(field, "missing")}), review=True)
        with self.assertRaises(ValueError):
            batch.build_copy(plan, archive({**local, batch.ROOT + OLD: "edited"}), replace_embedded=True)
        del local[name]
        with self.assertRaises(ValueError):
            batch.build_copy(plan, archive(local), replace_embedded=True)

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

    def test_dynamic_templates_and_custom_copy(self):
        old, new = manual_fixture(entries("v1.0")), manual_fixture(entries("v1.1", True))
        source, left = package("v1.0", old)
        target, right = package("v1.1", new)
        rule = replace(self.rule, old_hash=left["miz"], new_hash=right["miz"],
                       source=replace(self.rule.source, size=len(source), digest=left["sha256"]),
                       target=replace(self.rule.target, size=len(target), digest=right["sha256"]))
        plan = batch.prepare(rule, source, target, manual=True)
        auto = batch.prepare(rule, source, target)
        doc = batch._parse(old["mission"])
        country = doc["coalition"]["red"]["country"][1]
        client = country["helicopter"]["group"][1]
        client["route"]["points"].pop(2)
        client["units"][2] = dict(client["units"][1], unitId=45, name="Another", type="Other helo")
        # Also remove a whole fixed spawn client.
        del country["helicopter"]["group"][2]

        def pack():
            return archive(dict(old, mission="mission=" + table(doc)))

        changes = batch.ManualChanges()
        data = pack()
        labels = batch._review_or_build(plan, data, review=True, manual=changes)[2]
        self.assertEqual(changes, batch.ManualChanges((1, 1)))
        self.assertTrue(labels)
        with self.assertRaises(ValueError):
            batch.build_copy(auto, data)
        with self.assertRaises(ValueError):
            batch._review_or_build(plan, data, manual=changes, review=False)
        result = batch._review_or_build(plan, data, manual=changes, keep_aircraft=labels, review=False)
        with zipfile.ZipFile(io.BytesIO(result)) as saved:
            row = batch._parse(saved.read("mission"))["coalition"]["red"]["country"][1]
            self.assertEqual(row["helicopter"], country["helicopter"])

        # A player vehicle occupies both incoming IDs. Move only the incoming template.
        vehicle = group("My SAM", 5)
        vehicle.update(x=10, y=20)
        vehicle["units"][1].update(x=10, y=20, type="SAM")
        country["vehicle"]["group"][2] = vehicle
        country["vehicle"]["group"][1]["units"][1]["type"] = "My truck"
        data = pack()
        batch._review_or_build(plan, data, review=True, manual=changes)
        self.assertIn("Reassigned IDs · 2", changes.custom)
        self.assertIn("Truck-1", changes.custom)
        with self.assertRaises(ValueError):
            batch.build_copy(auto, data)
        with self.assertRaises(ValueError):
            batch._review_or_build(plan, data, manual=batch.ManualChanges(), review=False)
        output = batch._review_or_build(plan, data, manual=changes, review=False)
        with zipfile.ZipFile(io.BytesIO(output)) as saved:
            result = batch._parse(saved.read("mission"))
            row = result["coalition"]["red"]["country"][1]
            self.assertEqual(row["vehicle"], country["vehicle"])
            self.assertEqual(row["helicopter"], country["helicopter"])
            self.assertEqual(row["plane"]["group"][2]["name"], "RED_B")
            self.assertEqual(result["triggers"]["zones"][2]["x"], 20)
        original = old[batch.ROOT+CONFIG]
        old[batch.ROOT+CONFIG] = original.split("\n", 3)[-1]
        batch._review_or_build(plan, pack(), review=True, manual=changes)
        self.assertIn("Missing Config stamps", changes.custom)
        old[batch.ROOT+CONFIG] += "-- edited"
        with self.assertRaises(ValueError):
            batch._review_or_build(plan, pack(), review=True, manual=changes)
        old[batch.ROOT+CONFIG] = original
        doc["theatre"] = "Caucasus"
        with self.assertRaises(ValueError):
            batch._review_or_build(plan, pack(), review=True, manual=changes)

    def test_manual_aircraft_and_delayed_script(self):
        old = dict(self.old, mission=roster_mission(mission()))
        new = dict(entries("v1.1", True), mission=roster_mission(mission(True)))
        source, left = package("v1.0", old)
        target, right = package("v1.1", new)
        rule = replace(self.rule, old_hash=left["miz"], new_hash=right["miz"],
                       source=replace(self.rule.source, size=len(source), digest=left["sha256"]),
                       target=replace(self.rule.target, size=len(target), digest=right["sha256"]))
        plan = batch.prepare(rule, source, target, manual=True)
        auto = batch.prepare(rule, source, target)
        local = dict(old, mission=roster_mission(mission(), custom=True))
        with self.assertRaises(ValueError):
            batch.build_copy(auto, archive(local))
        delayed_script(local)
        data = archive(local)
        changes = batch.ManualChanges()
        batch._review_or_build(plan, data, review=True, manual=changes)
        self.assertEqual(changes.counts, (1, 1))
        self.assertEqual(changes.scripts, ("Local.lua — runs once after 5 s",))
        for approval in (None, batch.ManualChanges(), batch.ManualChanges(counts=(1, 1)),
                         batch.ManualChanges(scripts=changes.scripts)):
            with self.subTest(approval=approval), self.assertRaises(ValueError):
                batch._review_or_build(plan, data, review=False, manual=approval)
        result = batch._review_or_build(plan, data, review=False, manual=changes)
        with zipfile.ZipFile(io.BytesIO(result)) as z:
            doc = batch._parse(z.read("mission"))
            country = doc["coalition"]["red"]["country"][1]
            self.assertEqual([x["groupId"] for x in country["helicopter"]["group"].values()], [20, 30])
            self.assertEqual(country["plane"]["group"][2]["name"], "RED_B")
            self.assertEqual(doc["trig"], batch._parse(local["mission"])["trig"])
            self.assertEqual(z.read(batch.ROOT + "Local.lua"), b"-- preserved verbatim")
        # Applying a customized copy must not mutate the cached plan for another server.
        self.assertEqual(batch.build_copy(plan, archive(old)), batch.build_copy(auto, archive(old)))
        for before, after in ((b"c_time_after(5)", b"c_time_after(1)"), (b"triggerOnce", b"triggerContinuous"),
                              (b" mission.trig.func[1]=nil;", b""), (b'["seconds"]=5', b'["seconds"]=true'),
                              (b'["groupId"]=30', b'["groupId"]=20'), (b'["unitId"]=31', b'["unitId"]=11'),
                              (b'"Added-1"', b'"RED_B-1"'), (b'"Client"', b'"High"'), (b'"Helo"', b'"Jet"')):
            with self.subTest(before=before):
                self.assertIn(before, local["mission"])
                invalid = archive(dict(local, mission=local["mission"].replace(before, after)))
                with self.assertRaises(ValueError):
                    batch._review_or_build(plan, invalid, review=True, manual=batch.ManualChanges())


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

    def test_each_modified_mission_needs_its_own_confirmation(self):
        self.job.select(["0", "1"], {})
        self.one.config_changes, self.two.config_changes = 0, 42
        for replacements in ([], ["0"], ["1"], ["1", "2"]):
            with self.assertRaisesRegex(ValueError, "Confirm replacement"):
                self.job.start("writing", replacements)
            self.assertFalse(self.one.replace_embedded or self.two.replace_embedded)
        self.job.start("writing", ["0", "1"])
        self.assertTrue(self.one.replace_embedded and self.two.replace_embedded)

    def test_aircraft_approval_is_separate_from_config_and_per_mission(self):
        self.job.select(["0", "1"], {})
        self.one.config_changes = 2
        self.one.aircraft_settings = self.two.aircraft_settings = ("NewOption = true",)
        for approval in ([], ["0"], ["1"], ["1", "2"]):
            with self.assertRaisesRegex(ValueError, "Confirm the new aircraft settings"):
                self.job.start("writing", ["0"], approval)
            self.assertFalse(self.one.keep_aircraft or self.two.keep_aircraft or self.one.replace_embedded)
        self.job.start("writing", ["0"], ["0", "1"])
        self.assertTrue(self.one.keep_aircraft and self.two.keep_aircraft and self.one.replace_embedded)
        self.assertFalse(self.two.replace_embedded)

    def test_custom_approval_is_specific_to_each_mission(self):
        self.job.select(["0", "1"], {})
        self.one.manual = batch.ManualChanges(scripts=("Mine.lua",), custom="Custom")
        for ids, scripts in (([], ["0"]), (["1"], ["0"]), (["0", "1"], ["0"]), (["0"], [])):
            with self.assertRaises(ValueError):
                self.job.start("writing", allow_custom=ids, keep_scripts=scripts)
            self.assertFalse(self.one.allow_custom or self.two.allow_custom or self.one.keep_scripts)
        self.job.start("writing", allow_custom=["0"], keep_scripts=["0"])
        self.assertTrue(self.one.allow_custom and self.one.keep_scripts)
        self.assertFalse(self.two.allow_custom)

    def test_roster_and_script_consent_are_separate_and_per_mission(self):
        self.job.select(["0", "1"], {})
        self.one.manual = batch.ManualChanges((2, 1), ("Example.lua",))
        self.two.manual = batch.ManualChanges((1, 0))
        for slots, scripts in (([], ["0"]), (["0"], ["0"]), (["0", "1"], []), (["0", "1"], ["1"])):
            with self.assertRaises(ValueError):
                self.job.start("writing", keep_roster=slots, keep_scripts=scripts)
            self.assertFalse(self.one.keep_roster or self.two.keep_roster or self.one.keep_scripts)
        self.job.start("writing", keep_roster=["0", "1"], keep_scripts=["0"])
        self.assertTrue(self.one.keep_roster and self.two.keep_roster and self.one.keep_scripts)
        self.assertFalse(self.two.keep_scripts)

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

    async def test_unstamped_candidate_needs_unique_managed_files_and_version(self):
        fixture = CopyTests()
        fixture.setUp()
        directory = "D:/Missions"
        path = directory + "/Local_1.0.miz"
        data = manual_fixture(entries("v1.0"))
        data[batch.ROOT + CONFIG] = "FootholdConfigLoadedOk = true\n"
        data[batch.ROOT + "zoneCommanderv2.lua"] = "present"
        node = SimpleNamespace(name="agent", list_files=AsyncMock(return_value=[]),
                               read_file=AsyncMock(return_value=archive(data)),
                               list_directory=AsyncMock(side_effect=[("", [path]), ("", [])]))
        server = SimpleNamespace(node=node, is_remote=True, instance=SimpleNamespace(home="D:"),
                                 get_missions_dir=AsyncMock(return_value=directory))
        missions.clear_cache()
        self.addCleanup(missions.clear_cache)
        item, = await batch.inventory(server, fixture.rules([fixture.row]), "v1.1", 0)
        self.assertEqual(item.info.release, "")
        self.assertEqual(item.output, "Local_1.1.miz")
        self.assertEqual(item.rule, fixture.rule)
        self.assertIsNone(batch._candidate(archive(data), [fixture.rule, fixture.rule]))
        del data[batch.ROOT + OLD]
        self.assertIsNone(batch._candidate(archive(data), [fixture.rule]))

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
        plans = {fixture.rule.source: batch.prepare(fixture.rule, fixture.source, fixture.target, manual=True)}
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
        # A local script edit in the actual backup is replaced, but a resource conflict still blocks.
        data[backup] = archive({**fixture.old, batch.ROOT + OLD: "edited script"})
        await batch.review(server, item, plans)
        self.assertEqual(item.source_hash, filesupdate.digest(data[backup]))
        data[backup] = archive({**fixture.old, batch.ROOT + "extra.ogg": "sound"})
        await batch.review(server, item, plans)
        self.assertEqual(item.source_hash, filesupdate.digest(data[backup]))
        data[backup] = archive({**fixture.old, batch.ROOT + "extra.bin": "unknown"})
        await batch.review(server, item, plans)
        self.assertEqual(item.source_hash, filesupdate.digest(data[backup]))
        data[backup] = archive({k: v for k, v in fixture.old.items() if k != batch.ROOT + "dictionary"})
        with self.assertRaisesRegex(ValueError, "Modified or missing script"):
            await batch.review(server, item, plans)
        del data[backup]
        await batch.review(server, item, plans)
        self.assertEqual(item.source_path, path)

        # The active mission may have been re-saved by MizEdit without a matching .orig.
        import luadata
        compact = "mission = " + luadata.serialize(batch._parse(fixture.old["mission"]), indent="\t")
        data[path] = archive(dict(fixture.old, mission=compact))
        del data[dest]
        await batch.review(server, item, plans)
        self.assertFalse(item.manual.custom)
        with patch.object(missions, "_write_bytes", write):
            await batch.install(server, item, plans)
        with zipfile.ZipFile(io.BytesIO(data[dest])) as updated:
            self.assertEqual(batch._parse(updated.read("mission")), batch._parse(mission(True)))
