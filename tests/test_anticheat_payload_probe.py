"""Pins for the standalone DCS payload probe against a fake installation tree."""
from __future__ import annotations

import json
from pathlib import Path

from plugins.anticheat.tools import payload_probe

CLSID_A1 = "{AAAA1111-0000-0000-0000-000000000001}"
CLSID_A2 = "{AAAA1111-0000-0000-0000-000000000002}"
CLSID_A3 = "{AAAA1111-0000-0000-0000-000000000003}"
CLSID_S1 = "{BBBB2222-0000-0000-0000-000000000001}"

F16_FILE = """local unitPayloads = {
\t["name"] = "F-16C_50",
\t["payloads"] = {
\t\t[1] = {
\t\t\t["name"] = "CAP",
\t\t\t["pylons"] = {
\t\t\t\t[1] = { ["CLSID"] = "%s", ["num"] = 1 },
\t\t\t\t[2] = { ["CLSID"] = "%s", ["num"] = 2 },
\t\t\t},
\t\t},
\t\t[2] = {
\t\t\t["name"] = "STRIKE",
\t\t\t["pylons"] = {
\t\t\t\t[1] = { ["CLSID"] = "%s", ["num"] = 1 },
\t\t\t\t[2] = { ["CLSID"] = "%s", ["num"] = 2 },
\t\t\t},
\t\t},
\t},
}
unitPayloads
""" % (CLSID_A1, CLSID_A2, CLSID_A1, CLSID_A3)

SU33_FILE = """local unitPayloads = {
\t["name"] = "Su-33",
\t["payloads"] = {
\t\t[1] = {
\t\t\t["name"] = "INTERCEPT",
\t\t\t["pylons"] = {
\t\t\t\t[1] = { ["CLSID"] = "%s", ["num"] = 1 },
\t\t\t\t[2] = { ["CLSID"] = "%s", ["num"] = 2 },
\t\t\t},
\t\t},
\t},
}
unitPayloads
""" % (CLSID_S1, CLSID_A1)

MAP_FILE = """local wsTypes = {
\t["%s"] = { ["typeName"] = "weapons.missiles.AIM_120C", ["displayName"] = "AIM-120C" },
\t["%s"] = { ["typeName"] = "weapons.missiles.AIM_9X", ["displayName"] = "AIM-9X" },
\t["%s"] = { ["typeName"] = "weapons.missiles.AGM_65D", ["displayName"] = "AGM-65D" },
\t["%s"] = { ["typeName"] = "weapons.missiles.R_27ER", ["displayName"] = "R-27ER" },
}
return wsTypes
""" % (CLSID_A1, CLSID_A2, CLSID_A3, CLSID_S1)

OTHER_SCRIPT = """local settings = { ["enabled"] = true, ["limit"] = 12 }
return settings
"""


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _fake_install(root: Path, *, with_map: bool = True) -> Path:
    _write(root, "Mods/aircraft/F-16C/UnitPayloads/F-16C_50.lua", F16_FILE)
    _write(root, "Mods/aircraft/Su-33/UnitPayloads/Su-33.lua", SU33_FILE)
    _write(root, "Scripts/Database/settings.lua", OTHER_SCRIPT)
    if with_map:
        _write(root, "Scripts/Database/Weapons/db_weapons_data.lua", MAP_FILE)
    return root


def test_payloads_extracted_per_aircraft(tmp_path):
    summary = payload_probe.probe(_fake_install(tmp_path))
    assert summary["aircraft_count"] == 2
    f16 = summary["aircraft"]["F-16C_50"]
    assert f16["payload_count"] == 2
    assert f16["clsids"] == sorted([CLSID_A1, CLSID_A2, CLSID_A3])
    assert [p["name"] for p in f16["payloads"]] == ["CAP", "STRIKE"]
    assert f16["payloads"][0]["clsids"] == sorted([CLSID_A1, CLSID_A2])
    assert f16["payloads"][0]["pylons"][0] == {"pylon": 1, "clsid": CLSID_A1, "num": 1}
    su = summary["aircraft"]["Su-33"]
    assert su["payload_count"] == 1
    assert su["clsids"] == sorted([CLSID_A1, CLSID_S1])
    assert set(summary["distinct_clsids"]) == {CLSID_A1, CLSID_A2, CLSID_A3, CLSID_S1}
    assert summary["errors"] == []


def test_clsid_map_found_with_path_and_structure(tmp_path):
    summary = payload_probe.probe(_fake_install(tmp_path, with_map=True))
    mapping = summary["mapping"]
    assert mapping["found"] is True
    assert mapping["path"] == "Scripts/Database/Weapons/db_weapons_data.lua"
    best = mapping["best"]
    assert best["matched_clsids"] == 4
    assert best["mapped_names"] == 4
    assert best["parse_error"] is None
    mapped = {item["clsid"]: item["name"] for item in best["sample"]}
    assert mapped[CLSID_A1] == "weapons.missiles.AIM_120C"
    assert mapped[CLSID_S1] == "weapons.missiles.R_27ER"


def test_clsid_map_not_found_when_no_script_references_the_clsids(tmp_path):
    summary = payload_probe.probe(_fake_install(tmp_path, with_map=False))
    mapping = summary["mapping"]
    assert mapping["found"] is False
    assert mapping["path"] is None
    assert mapping["best"] is None
    assert mapping["files"] == []


def test_output_json_shape_and_cli(tmp_path, capsys):
    root = _fake_install(tmp_path)
    out = tmp_path / "out" / "payload_probe.json"
    assert payload_probe.main(["--dcs", str(root), "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "Aircraft scanned: 2" in printed
    assert "Distinct CLSIDs: 4" in printed
    assert "CLSID->name map: found in Scripts/Database/Weapons/db_weapons_data.lua" in printed

    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["dcs"] == str(root.resolve())
    assert data["aircraft_count"] == 2
    assert data["distinct_clsid_count"] == 4
    assert set(data["aircraft"]) == {"F-16C_50", "Su-33"}
    assert 1 <= len(data["samples"]) <= 2
    sample = data["samples"][0]
    assert set(sample) == {"aircraft", "file", "payload"}
    assert {"name", "keys", "pylon_count", "pylons", "truncated"} == set(sample["payload"])
    assert data["mapping"]["found"] is True
    assert data["mapping"]["best"]["path"] == "Scripts/Database/Weapons/db_weapons_data.lua"
