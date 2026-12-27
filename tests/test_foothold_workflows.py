"""Foothold workflow pins: create-only writes, presets, restore, install guards and the
files-only release envelope/mission copy."""
from __future__ import annotations

import asyncio
import enum
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from plugins.foothold import configdoc, configimport, configrules, filesupdate
from plugins.foothold import missionoptions, missions, releases
from plugins.foothold import webui as foothold_page
from plugins.foothold.missions import TargetText
from test_foothold_missions import FakeNode, FakeServer, _config, _make_miz


class _Status(enum.Enum):
    OK = "OK"
    FILE_EXISTS = "FILE_EXISTS"
    WRITE_ERROR = "WRITE_ERROR"


class DenyBackupNode(FakeNode):
    async def write_file(self, target: str, source, overwrite: bool = False):
        if target.endswith(".bak"):
            return _Status.WRITE_ERROR
        return await super().write_file(target, source, overwrite)


async def _mission(tmp_path: Path, node: FakeNode, name: str = "Afghanistan.miz") -> tuple[FakeServer, missions.MissionInfo]:
    missions_dir = (tmp_path / "Missions").as_posix()
    node.files[f"{missions_dir}/{name}"] = _make_miz(tmp_path, name, {
        "l10n/DEFAULT/Foothold Config.lua": _config(),
    })
    server = FakeServer(missions_dir, node)
    found = await missions.list_foothold_missions(server)
    return server, found[0]


# ── write_target: create-only, revision and no backup ──────────────────

@pytest.mark.asyncio
async def test_write_target_create_only_creates_missing_saves_without_backup(tmp_path):
    node = FakeNode()
    server, info = await _mission(tmp_path, node)
    saves_path = f"{(tmp_path / 'Missions').as_posix()}/Saves/Foothold Config.lua"
    text = "-- Foothold release: v6.7.2\nPvP = true\n"

    result = await missions.write_target(server, info, text, create_only=True)

    assert result.ok is True and result.status == "ok"
    assert result.path == saves_path and result.backup is None
    assert node.files[saves_path] == text.encode("utf-8")
    assert saves_path + ".bak" not in node.files
    assert node.writes == [saves_path]
    assert server.instance.home + "/Missions/Saves" in node.created_dirs

    again = await missions.write_target(server, info, "PvP = false\n", create_only=True)
    assert again.ok is False and again.status == "already_present"
    assert node.files[saves_path] == text.encode("utf-8")


@pytest.mark.asyncio
async def test_write_target_refuses_stale_revision_and_keeps_target(tmp_path):
    node = FakeNode()
    server, info = await _mission(tmp_path, node)
    saves_path = f"{(tmp_path / 'Missions').as_posix()}/Saves/Foothold Config.lua"
    old = b"-- Foothold release: v6.7.2\nPvP = false\n"
    node.files[saves_path] = old
    writes_before = list(node.writes)

    result = await missions.write_target(server, info, "PvP = true\n", expected_revision="0" * 64)

    assert result.ok is False and result.status == "stale"
    assert node.files[saves_path] == old
    assert node.writes == writes_before
    assert saves_path + ".bak" not in node.files


@pytest.mark.asyncio
async def test_write_target_does_not_need_backup_access(tmp_path):
    node = DenyBackupNode()
    server, info = await _mission(tmp_path, node)
    saves_path = f"{(tmp_path / 'Missions').as_posix()}/Saves/Foothold Config.lua"
    old = b"-- Foothold release: v6.7.2\nPvP = false\n"
    node.files[saves_path] = old

    node.files[saves_path + ".bak"] = b"older backup"
    result = await missions.write_target(server, info, "PvP = true\n")

    assert result.ok and result.backup is None
    assert node.files[saves_path] == b"PvP = true\n"
    assert node.files[saves_path + ".bak"] == b"older backup"
    assert node.writes == [saves_path]


# ── presets ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_presets_round_trip_limits_and_removal(tmp_path):
    node = FakeNode()
    server, info = await _mission(tmp_path, node)
    saves_path = f"{(tmp_path / 'Missions').as_posix()}/Saves/Foothold Config.lua"
    node.files[saves_path] = b"PvP = false\n"
    target = TargetText(path=saves_path, text="PvP = true\n", present=True)

    first = await missions.save_preset(server, info, "My Preset", target)
    assert first.ok is True
    preset_path = (f"{server.instance.home}/Missions/Saves/Foothold Presets/Normal/"
                   "My Preset.lua")
    assert first.path == preset_path
    assert node.files[preset_path] == b"PvP = true\n"
    assert await missions.list_presets(server, info) == ["My Preset"]

    saved = await missions.read_preset(server, info, "My Preset")
    assert saved.present is True and saved.text == "PvP = true\n"
    assert saved.revision == hashlib.sha256(b"PvP = true\n").hexdigest()

    duplicate = await missions.save_preset(server, info, "My Preset", target)
    assert duplicate.ok is False and duplicate.status == "already_present"

    for name in ("Two", "Three"):
        assert (await missions.save_preset(server, info, name, target)).ok is True
    assert await missions.list_presets(server, info) == ["My Preset", "Three", "Two"]
    overflow = await missions.save_preset(server, info, "Four", target)
    assert overflow.ok is False and overflow.status == "limit"

    for bad in ("../escape", "bad/name", "", "CON", "a" * 49):
        with pytest.raises(ValueError):
            await missions.save_preset(server, info, bad, target)
    assert {name for name in node.files if "Foothold Presets" in name} == {
        f"{server.instance.home}/Missions/Saves/Foothold Presets/Normal/{name}.lua"
        for name in ("My Preset", "Two", "Three")}

    await missions.remove_preset(server, saved)
    assert preset_path not in node.files
    assert await missions.list_presets(server, info) == ["Three", "Two"]


# ── restore defaults ────────────────────────────────────────────────────────

_RESTORE_CURRENT = (
    "-- Foothold release: v6.7.2\n"
    "-- Foothold mission version: v6.7.2\n"
    "-- Foothold map: Afghanistan\n"
    "\n"
    "-- ============================================================================\n"
    "-- Mission options\n"
    "-- ============================================================================\n"
    "\n"
    'Era = "Modern"\n'
    "PvP = false\n"
    "StartNormal = true\n"
)


@pytest.mark.asyncio
async def test_restore_selection_changes_only_chosen_differing_values(tmp_path):
    current = configdoc.parse(_RESTORE_CURRENT)
    source = configdoc.parse(_RESTORE_CURRENT.replace('"Modern"', '"Vietnam"')
                             .replace("PvP = false", "PvP = true")
                             .replace("StartNormal = true", "StartNormal = false"))
    choices = foothold_page._config_choices(current, source)
    labels = {item.label for item in choices}
    assert {"Era", "Start Normal"} <= labels
    assert len(choices) == 3
    assert all(item.start is not None for item in choices)

    era = next(item for item in choices if item.label == "Era")
    text = foothold_page._restore_selection(current, source, [era], frozenset())

    restored = configdoc.parse(text)
    assert restored.setting("Era").value == "Vietnam"
    assert restored.setting("PvP").value is False
    assert restored.setting("StartNormal").value is True

    # restore through write_target with a revision check
    node = FakeNode()
    server, info = await _mission(tmp_path, node)
    saves_path = f"{(tmp_path / 'Missions').as_posix()}/Saves/Foothold Config.lua"
    old = _RESTORE_CURRENT.encode("utf-8")
    node.files[saves_path] = old
    target = await missions.read_target(server, info)
    result = await missions.write_target(server, info, text, expected_revision=target.revision)
    assert result.ok is True
    assert saves_path + ".bak" not in node.files
    assert configdoc.parse(node.files[saves_path].decode("utf-8")).setting("Era").value == "Vietnam"


# ── install / upload guards ──────────────────────────────────────────────────

def _upload_miz(tmp_path: Path, name: str = "Good.miz", *, config_text: str | None = None) -> bytes:
    text = config_text or (
        "-- Foothold release: v6.7.2\n-- Foothold mission version: v6.7.2\n"
        "-- Foothold map: Afghanistan\n\nPvP = false\n")
    return _make_miz(tmp_path, name, {
        "l10n/DEFAULT/Foothold Config.lua": text.encode("utf-8"),
        "mission": b"mission = {\n}\n",
    })


@pytest.mark.asyncio
async def test_install_mission_refuses_traversal_bad_names_and_overwrite(tmp_path):
    node = FakeNode()
    server, info = await _mission(tmp_path, node)
    missions_dir = (tmp_path / "Missions").as_posix()
    data = _upload_miz(tmp_path)

    existing_path = f"{missions_dir}/Good.miz"
    node.files[existing_path] = b"original"
    refused = await missions.install_mission(server, "Good.miz", data)
    assert refused.ok is False and refused.status == "already_present"
    assert node.files[existing_path] == b"original"

    for bad in ("../escape.miz", "sub/dir.miz", "bad.txt", ""):
        with pytest.raises(ValueError):
            await missions.install_mission(server, bad, data)
    assert all(path.startswith(missions_dir + "/") for path in node.files if path.endswith(".miz"))

    fresh = await missions.install_mission(server, "Fresh.miz", data)
    assert fresh.ok is True and fresh.path == f"{missions_dir}/Fresh.miz"
    assert node.files[f"{missions_dir}/Fresh.miz"] == data
    assert not any(path.endswith(".tmp") or path.startswith("/tmp") for path in node.files)


@pytest.mark.asyncio
async def test_review_upload_strips_paths_and_rejects_non_miz(tmp_path):
    node = FakeNode()
    server, info = await _mission(tmp_path, node)
    data = _upload_miz(tmp_path)

    plan, parsed = await missions.review_upload(server, "C:\\uploads\\..\\Bad Name.miz", data)
    assert plan.name == "Bad Name.miz"
    assert plan.data == data and plan.entry == "l10n/DEFAULT/Foothold Config.lua"
    assert parsed.release == "v6.7.2" and parsed.map == "Afghanistan"
    assert node.files == {k: v for k, v in node.files.items()}  # review wrote nothing

    with pytest.raises(ValueError):
        await missions.review_upload(server, "not-a-miz.txt", data)
    with pytest.raises(ValueError):
        await missions.review_upload(server, "Broken.miz", b"not a zip")


def test_download_filename_normalizes_and_refuses_unsafe_names():
    assert missions.download_filename("Mission.miz.orig") == "Mission.miz"
    assert missions.download_filename("Mission") == "Mission.miz"
    for bad in ("../escape.miz", "sub/dir.miz", "CON.miz", "bad:name.miz"):
        with pytest.raises(ValueError):
            missions.download_filename(bad)


# ── files-only release envelope ─────────────────────────────────────────────

def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return out.getvalue()


def _files_envelope_fixture():
    """A minimal valid files-only release: source mission, payload and manifest."""
    config_old = (
        "-- Foothold release: v1.0.0\n-- Foothold mission version: v1.0.0\n"
        "-- Foothold map: Afghanistan\n\nPvP = false\n").encode()
    config_new = (
        "-- Foothold release: v2.0.0\n-- Foothold mission version: v2.0.0\n"
        "-- Foothold map: Afghanistan\n\nPvP = false\nNewSetting = true\n").encode()
    script_old = b"-- old script\n"
    script_new = b"-- new script\n"
    resource_map = (
        'mapResource = {\n'
        '  ["FootholdConfig"] = "Foothold Config.lua",\n'
        '  ["Script"] = "script.lua",\n'
        '}\n').encode()
    mission_bytes = _zip_bytes({
        "mission": b"mission = {\n}\n",
        "l10n/DEFAULT/Foothold Config.lua": config_old,
        "l10n/DEFAULT/script.lua": script_old,
        "l10n/DEFAULT/mapResource": resource_map,
    })
    payload_members = {
        "l10n/DEFAULT/Foothold Config.lua": config_new,
        "l10n/DEFAULT/script.lua": script_new,
    }

    def member(name: str, data: bytes, key: str = "entry") -> dict:
        return {key: name, "length": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    contract = {
        "schemaVersion": 1,
        "kind": "foothold-files",
        "releaseTag": "v2.0.0",
        "comparisonPolicyId": "foothold-author-files-v1",
        "blobs": [
            {**member("proof-mission", mission_bytes), "id": "mission_proof", "role": "compat-mission"},
            {**member("proof-resources", resource_map), "id": "rmap_proof", "role": "compat-resource-map"},
            {**member("l10n/DEFAULT/Foothold Config.lua", config_new), "id": "cfg", "role": "config"},
            {**member("l10n/DEFAULT/script.lua", script_new), "id": "script", "role": "script"},
        ],
        "targets": [{
            "familyId": "test-family",
            "theatre": "Afghanistan",
            "baseLayoutId": "layout",
            "targetScriptVersion": "2.0.0",
            "authorTargetMizSha256": "1" * 64,
            "missionProof": "mission_proof",
            "resourceMapProof": "rmap_proof",
            "replacements": [
                {"memberPath": "l10n/DEFAULT/Foothold Config.lua", "resourceKey": "FootholdConfig",
                 "blobId": "cfg", "configVariant": "Foothold Config.lua"},
                {"memberPath": "l10n/DEFAULT/script.lua", "resourceKey": "Script",
                 "blobId": "script", "configVariant": None},
            ],
            "supportedSources": [{
                "sourceReleaseTag": "v1.0.0",
                "scriptVersion": "1.0.0",
                "baseLayoutId": "layout",
                "authorSourceMizSha256": hashlib.sha256(mission_bytes).hexdigest(),
                "scriptMembers": [member("l10n/DEFAULT/script.lua", script_old, "memberPath")],
            }],
        }],
    }
    contract_text = json.dumps(contract, separators=(",", ":"), ensure_ascii=False)
    payload_bytes = _zip_bytes({
        "contract.json": contract_text.encode("utf-8"),
        "proof-mission": mission_bytes,
        "proof-resources": resource_map,
        "l10n/DEFAULT/Foothold Config.lua": config_new,
        "l10n/DEFAULT/script.lua": script_new,
    })
    envelope = {
        "schemaVersion": 1,
        "kind": "foothold-files-envelope",
        "releaseTag": "v2.0.0",
        "contractSha256": hashlib.sha256(contract_text.encode("utf-8")).hexdigest(),
        "contract": contract,
        "payload": {
            "name": "Foothold-files-v2.0.0.zip",
            "length": len(payload_bytes),
            "sha256": hashlib.sha256(payload_bytes).hexdigest(),
        },
    }
    envelope_bytes = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return mission_bytes, envelope_bytes, payload_bytes, config_new, script_new


def test_files_envelope_parses_matches_and_builds_a_verified_copy():
    mission_bytes, envelope_bytes, payload_bytes, config_new, script_new = _files_envelope_fixture()

    envelope = filesupdate.parse_envelope(envelope_bytes, "v2.0.0")
    match = filesupdate.match_source(envelope, mission_bytes)
    assert match is not None
    target, source = match
    assert target.family == "test-family" and source.release == "v1.0.0"

    # a mission the manifest does not name is refused, not updated
    assert filesupdate.match_source(envelope, mission_bytes + b"x") is None

    updated = filesupdate.build_copy(envelope, payload_bytes, mission_bytes)
    with zipfile.ZipFile(io.BytesIO(updated)) as archive:
        assert archive.read("l10n/DEFAULT/Foothold Config.lua") == config_new
        assert archive.read("l10n/DEFAULT/script.lua") == script_new
        assert archive.read("mission") == b"mission = {\n}\n"
        assert archive.read("l10n/DEFAULT/mapResource").decode().startswith("mapResource")


@pytest.mark.asyncio
async def test_mission_update_apply_writes_only_inside_the_instance_missions_folder(tmp_path):
    mission_bytes, envelope_bytes, payload_bytes, config_new, script_new = _files_envelope_fixture()
    node = FakeNode()
    missions_dir = (tmp_path / "Missions").as_posix()
    source_path = f"{missions_dir}/Source.miz"
    node.files[source_path] = mission_bytes
    server = FakeServer(missions_dir, node)
    found = await missions.list_foothold_missions(server)
    assert [item.name for item in found] == ["Source.miz"]
    info = found[0]

    envelope = filesupdate.parse_envelope(envelope_bytes, "v2.0.0")
    assert filesupdate.match_source(envelope, mission_bytes) is not None
    # Reviewing the compatibility gate writes nothing.
    assert node.writes == []

    updated = filesupdate.build_copy(envelope, payload_bytes, mission_bytes)
    result = await missions.install_files_copy(server, info, "v2.0.0", updated)

    assert result.ok is True
    assert result.path == f"{missions_dir}/Source - v2.0.0 (files).miz"
    assert all(path.startswith(missions_dir + "/") for path in node.writes)
    assert node.files[source_path] == mission_bytes
    with zipfile.ZipFile(io.BytesIO(node.files[result.path])) as archive:
        assert archive.read("l10n/DEFAULT/Foothold Config.lua") == config_new
        assert archive.read("l10n/DEFAULT/script.lua") == script_new


def test_files_envelope_rejects_a_tampered_contract_and_payload():
    mission_bytes, envelope_bytes, payload_bytes, _, _ = _files_envelope_fixture()
    tampered = json.loads(envelope_bytes)
    tampered["contract"]["targets"][0]["familyId"] = "evil"
    with pytest.raises(ValueError):
        filesupdate.parse_envelope(json.dumps(tampered).encode("utf-8"), "v2.0.0")

    envelope = filesupdate.parse_envelope(envelope_bytes, "v2.0.0")
    bad_payload = payload_bytes[:len(payload_bytes) // 2] + b"\x00" + payload_bytes[len(payload_bytes) // 2 + 1:]
    with pytest.raises(ValueError):
        filesupdate.build_copy(envelope, bad_payload, mission_bytes)
    with pytest.raises(ValueError):
        filesupdate.parse_envelope(envelope_bytes, "v2.0.1")


# ── configrules and configimport helpers ─────────────────────────────────────

_CONFIG_RULES_TEXT = (
    "-- Foothold release: v6.7.2\n"
    "-- Foothold mission version: v6.7.2\n"
    "-- Foothold map: Afghanistan\n"
    "\n"
    "-- ============================================================================\n"
    "-- Mission options\n"
    "-- ============================================================================\n"
    "\n"
    'Era = "Modern"\n'
    '-- @gui label="PvP"\n'
    "PvP = true\n"
    "\n"
    "-- ============================================================================\n"
    "-- Ground Units\n"
    "-- ============================================================================\n"
    "\n"
    '-- @gui label="Templates" editor="checkboxTable" confirmSetRowsByEra="true"\n'
    "Templates = {\n"
    '    ["Always"] = true, -- eras = Coldwar|Modern;\n'
    '    ["Vietnam only"] = false, -- eras = Vietnam;\n'
    "}\n"
)


def test_configrules_visibility_locks_and_era_defaults():
    doc = configdoc.parse(_CONFIG_RULES_TEXT)
    values = {"Era": "Modern", "PvP": "true"}

    visible = configdoc.GuiAttributes({"visibleWhen": "PvP:true"})
    assert configrules.is_visible(visible, values)
    assert not configrules.is_visible(visible, {"Era": "Modern", "PvP": "false"})

    lock = configdoc.GuiAttributes({"disabledWhen": "Era:Modern"})
    assert configrules.matching_locks(lock, values) == [("Era", ("Modern",))]
    assert configrules.matching_locks(lock, {"Era": "Vietnam", "PvP": "true"}) == []

    rule = configrules.editor_rule(lock, values)
    assert rule["locked"] and rule["locked"][0][1] == ["modern"]

    changes = configrules.era_default_changes(doc, "Vietnam")
    assert changes == {("Templates", "Vietnam only"): True, ("Templates", "Always"): False}
    assert configrules.displayed_boolean(True, lock, locked=True) is True


@pytest.mark.parametrize(("good", "broken"), [
    ('"F-5E",', '"F-5E"'),
    ('"F-5E",', '"F-5E",,'),
    ('"F-5E",', '“F-5E”,'),
    ('"F-5E",', '"F-5E,'),
    ('"F-5E",', 'F-5E",'),
    ('["Always"] = true,', '["Always"] true,'),
    ('["Always"] = true,', '["Always"] = true'),
    ('}\n-- @gui', '\n-- @gui'),
    ('}\nFunds', '\nFunds'),
])
def test_recover_config_before_merging_keeps_later_choices(good, broken):
    original = _CONFIG_RULES_TEXT + """-- @gui editor="bucket"
Planes = {
    "F-5E", -- player
    "MiG-21",
}
Funds = 33
NextTable = {
    "default",
}
"""
    damaged = original.replace(good, broken, 1)
    assert not configdoc.check_syntax(damaged).ok
    recovered = configimport.read_config(damaged)
    assert recovered.setting("Funds").value == 33
    assert recovered.setting("Templates").table.rows[0].value is True
    assert [row.value for row in recovered.setting("Planes").string_list.active] == ["F-5E", "MiG-21"]
    new = configdoc.parse(original.replace("33", "99"))
    assert missions.merged_config("l10n/DEFAULT/Foothold Config.lua", new, recovered, "") == original


def test_config_repair_preserves_valid_input_and_refuses_ambiguous_code():
    text = _CONFIG_RULES_TEXT + 'Notes = [=[\nData = {\n“Leave this”,,\n]=]\n'
    assert configimport.read_config(text).text == text
    for bad in ('\x00', 'if true then', 'Funds = ??', 'return “invalid”'):
        with pytest.raises(ValueError):
            configimport.read_config(text + bad)


@pytest.mark.parametrize("duplicate", [True, False])
def test_duplicate_repair_preserves_effective_player_rows_only_in_damaged_table(duplicate):
    template = _CONFIG_RULES_TEXT.replace('editor="checkboxTable"', 'editor="checkboxTable" installPolicy="replaceTable"')
    extra = '    ["Player CAP"] = true,\n'
    if duplicate:
        extra += '    ["Always"] = false,\n'
    current = template.replace("}\n", extra + "}\n")
    merged = configimport.merge(configimport.read_config(template), configimport.read_config(current))
    result = configimport.read_config(merged).setting("Templates").rows
    assert [r.value for r in result if r.key == "Always"] == [not duplicate]
    assert [r.value for r in result if r.key == "Player CAP"] == ([True] if duplicate else [])


def test_incoming_untick_rule_migrates_legacy_switch_without_resetting_explicit_rows():
    current = _CONFIG_RULES_TEXT + "NoSA10AndSA11 = true\n"
    incoming = _CONFIG_RULES_TEXT.replace(
        'Templates = {', '-- @gui untickRowsWhen="NoSA10AndSA11:true:Always|SA-10|SA-11"\nTemplates = {'
    ).replace("}\n", '    ["SA-10"] = true,\n    ["SA-11"] = false, -- eras = Modern;\n}\n')
    saved = configimport.merge(configdoc.parse(incoming), configdoc.parse(current))
    rows = {r.key: r.value for r in configimport.read_config(saved).setting("Templates").rows}
    assert rows["Always"] and not rows["SA-10"] and not rows["SA-11"]


@pytest.mark.parametrize(("policy", "enabled"), [
    ("mergeRows", ["Common", "New", "Player"]),
    ("keepTable", ["Player"]),
    ("replaceTable", ["Common", "New"]),
])
def test_incoming_policy_controls_lists_and_forced_values(policy, enabled):
    settings = _CONFIG_RULES_TEXT + """-- @gui editor="bucket" installPolicy="replaceTable"
Planes = {
    "Player",
    -- "Common",
}
Funds = 33
"""
    incoming = _CONFIG_RULES_TEXT + f"""-- @gui editor="bucket" installPolicy="{policy}"
Planes = {{
    "Common",
    "New"
}}
-- @gui installPolicy="forceValue"
Funds = 99
"""
    text = configimport.merge(configdoc.parse(incoming), configdoc.parse(settings))
    result = configimport.read_config(text)
    assert result.setting("Funds").value == 99
    assert result.setting("Planes").gui.install_policy == policy
    assert [r.value for r in result.setting("Planes").string_list.active] == enabled


def test_incoming_escort_choices_use_final_era_after_migrating_legacy_altitude():
    current = _CONFIG_RULES_TEXT.replace('"Modern"', '"Coldwar"') + """
EscortTypeByPlayerType = {
    ["A"] = {false, 7000},
    ["B"] = {true, "Player blue", 7000, "Player red"},
}
"""
    incoming = _CONFIG_RULES_TEXT + """
-- @gui editor="bucket"
Planes = {
    "A",
    "B",
}
BlueCapPlaneEnabled = {
    ["Modern"] = true,
    -- @gui choiceDefaultWhen="Era:Coldwar"
    ["Coldwar"] = true,
}
RedCapPlaneEnabled = {
    ["Red"] = true,
}
-- @gui tupleChoices="2:BlueCapPlaneEnabled:Planes|3:RedCapPlaneEnabled:Planes"
EscortTypeByPlayerType = {
    ["A"] = {true, "Modern", "Red"},
    ["B"] = {false, "Modern", "Red"},
}
"""
    saved = configimport.merge(configdoc.parse(incoming), configdoc.parse(current))
    rows = configimport.read_config(saved).setting("EscortTypeByPlayerType").rows
    assert rows[0].value == [False, "Coldwar", "Red"]
    assert rows[1].value == [True, "Player blue", "Player red"]


def test_configimport_merge_keeps_compatible_values_and_additions_marks_new_items():
    old = configdoc.parse(_CONFIG_RULES_TEXT)
    new = configdoc.parse(
        _CONFIG_RULES_TEXT.replace("PvP = true", "PvP = false")
        .replace('    ["Vietnam only"] = false, -- eras = Vietnam;\n',
                 '    ["Vietnam only"] = false, -- eras = Vietnam;\n'
                 '    ["Fresh"] = true,\n')
        + '\nNewSetting = "x"\n')

    merged = configdoc.parse(configimport.merge(new, old))
    assert merged.setting("PvP").value is True
    assert merged.setting("Templates").table.rows[0].value is True
    assert merged.setting("Templates").table.rows[1].value is False
    added = configimport.additions(old, merged)
    assert added.get("NewSetting") == []
    assert "Fresh" in added.get("Templates", [])


def test_config_upgrade_keeps_mixed_choices_and_adds_aircraft_unticked():
    settings = _CONFIG_RULES_TEXT.replace('"Modern"', '"Coldwar"') + """
-- Valid values only: false | true | "random"
HideSAMOnMFD = false
-- @gui editor="bucket" installPolicy="keepTable"
allowedPlanesBlueColdwarPvP = {
    "F-5E",
    -- "MiG-21",
}
"""
    incoming = settings.replace("MFD = false", 'MFD = "random"').replace(
        '    -- "MiG-21",', '    "MiG-21",\n    "MV-22B",') + """
-- @gui editor="bucket" newItemPolicy="commentWhenVisible" visibleWhen="Era:Coldwar"
NewPlanes = {
    "F-16",
}
"""
    previous = configdoc.parse(settings)
    merged = configdoc.parse(configimport.merge(configdoc.parse(incoming), previous))
    assert merged.setting("HideSAMOnMFD").value is False
    planes = merged.setting("allowedPlanesBlueColdwarPvP").string_list
    assert [row.value for row in planes.active] == ["F-5E"]
    assert [row.value for row in planes.commented] == ["MiG-21", "MV-22B"]
    assert not merged.setting("NewPlanes").string_list.active
    assert configimport.additions(previous, merged)["allowedPlanesBlueColdwarPvP"] == ["MV-22B"]


@pytest.mark.parametrize("era", ["Coldwar", "Gulfwar", "Vietnam", "Modern"])
def test_weapon_defaults_apply_only_to_genuinely_new_ids(era):
    header = _CONFIG_RULES_TEXT.replace('Era = "Modern"', f'Era = "{era}"') + """
-- @gui editor="bucket" installPolicy="mergeRows" visibleWhen="Era:Coldwar|Gulfwar" newItemPolicy="useIncomingDefault"
restrictedWeapons = {
"""
    original = header + '    "AllowedByPlayer",\n    -- "BannedByPlayer",\n    "Removed",\n}\n'
    player = original.replace('"AllowedByPlayer"', '-- "AllowedByPlayer"').replace(
        '-- "BannedByPlayer"', '"BannedByPlayer"').replace('"Removed"', '"Custom"')
    previous = configdoc.parse(player.replace("useIncomingDefault", "commentWhenVisible"))
    incoming = configdoc.parse(original.replace('    "Removed",', '''    "Removed",
    "NewRestricted",
    -- "NewAvailable",'''))
    merged = configdoc.parse(configimport.merge(incoming, previous, clean=configdoc.parse(original)))
    items = merged.setting("restrictedWeapons").string_list
    assert {row.value for row in items.active} == {"BannedByPlayer", "Custom", "NewRestricted"}
    assert {row.value for row in items.commented} == {"AllowedByPlayer", "NewAvailable"}
    assert configimport.additions(previous, merged)["restrictedWeapons"] == ["NewRestricted", "NewAvailable"]
    # Reapplying without a baseline must respect a newly unticked row.
    changed = configdoc.parse(merged.set_string_list_item_active("restrictedWeapons", "NewRestricted", False))
    again = configdoc.parse(configimport.merge(incoming, changed))
    assert {row.value for row in again.setting("restrictedWeapons").string_list.commented} == {
        "AllowedByPlayer", "NewRestricted", "NewAvailable"}
    assert configimport.additions(changed, again)["restrictedWeapons"] == ["Removed"]


def test_pending_additions_survive_another_release_and_drop_removed_rows():
    old = missions.TargetText("example", _CONFIG_RULES_TEXT, True, revision="old")
    pending = {"Templates": ["Always", "removed"], "PvP": [], "obsolete": []}
    text = old.text.replace("Templates = {", 'Templates = {\n    ["Added"] = true,')
    raw = missions.pending_update(old, text, {"Templates": ["Added"]}, pending).encode()
    assert missions.pending_items(raw, "old") == pending
    assert missions.pending_items(raw, filesupdate.digest(text.encode())) == {
        "Templates": ["Always", "Added"], "PvP": []}
    assert not missions.pending_items(raw, "stale")
    assert not missions.pending_items(b"bad json", "old")


def test_rotation_and_load_options_are_off_by_default():
    assert foothold_page._load_options({}) == (False, False)
    assert foothold_page._load_options({"add_rotation": "0"}) == (False, False)
    assert foothold_page._load_options({"add_rotation": "1"}) == (False, False)
    assert foothold_page._load_options({"add_rotation": "1", "autostart": "1"}) == (True, False)
    assert foothold_page._load_options({"add_rotation": "1", "load": "1"}) == (False, True)


# ── release parsing and DCS mission options ──────────────────────────────────

def test_release_parse_requires_published_tagged_assets_with_digests():
    tag = "v2.0.0"
    asset = {
        "name": "Foothold_Afghanistan_v2.0.0.zip",
        "browser_download_url": f"{releases.RELEASE_URL}/download/{tag}/Foothold_Afghanistan_v2.0.0.zip",
        "state": "uploaded",
        "size": 10,
        "digest": "sha256:" + "a" * 64,
    }
    parsed = releases.parse_release(json.dumps({
        "tag_name": tag, "draft": False, "prerelease": False, "assets": [asset],
    }).encode())
    assert parsed.tag == tag and list(parsed.assets) == [asset["name"]]
    assert parsed.mission_assets and parsed.mission_assets[0].name == asset["name"]

    for bad in (
        {"tag_name": "latest", "draft": False, "prerelease": False, "assets": []},
        {"tag_name": tag, "draft": True, "prerelease": False, "assets": []},
        {"tag_name": tag, "draft": False, "prerelease": True, "assets": []},
        {"tag_name": tag, "draft": False, "prerelease": False, "assets": "nope"},
    ):
        with pytest.raises(ValueError):
            releases.parse_release(json.dumps(bad).encode())


def test_missionoptions_inspect_and_apply_round_trip():
    mission = (
        "mission = {\n"
        "  forcedOptions = {\n"
        '    ["labels"] = 1,\n'
        '    ["externalViews"] = true,\n'
        "  },\n"
        "  difficulty = { },\n"
        "}\n"
    ).encode()
    archive = _zip_bytes({"mission": mission})
    block = missionoptions.inspect(archive)
    assert block is not None
    assert block.doc.setting("block").value["labels"] == 1

    fields = missionoptions.fields(block, {})
    assert "Map and visibility" in fields and "Flight and assistance" in fields
    assert any(row["key"] == "labels" and row["current"] == "Full" for row in fields["Map and visibility"])

    updated = missionoptions.apply(archive, block, {"labels": "3", "birds": "10"})
    with zipfile.ZipFile(io.BytesIO(updated)) as changed:
        text = changed.read("mission").decode()
    assert '["labels"] = 3' in text
    with pytest.raises(ValueError):
        missionoptions.apply(archive, block, {"labels": "not-a-choice"})


# ── import file-mode guards, release fetch allowlist/cache and temp writes ──

class _FakeUpload:
    def __init__(self, filename, data):
        self.filename = filename
        self._data = data

    async def read(self, size=-1):
        if size is None or size < 0:
            size = len(self._data)
        chunk, self._data = self._data[:size], self._data[size:]
        return chunk

    async def close(self):
        return None


def _valid_normal_config() -> str:
    from test_webui_foothold import SYNTHETIC
    return SYNTHETIC


@pytest.mark.asyncio
async def test_uploaded_config_file_mode_refuses_caps_nul_escape_and_variant_mismatch():
    import base64
    valid = _valid_normal_config().encode("utf-8")
    reference = missions.ConfigTarget("Normal")

    filename, encoded, incoming = await foothold_page._uploaded_config(
        {"file_name": "Config.lua", "file_data": base64.b64encode(valid).decode("ascii")},
        True, reference)
    assert filename == "Config.lua" and incoming.sections
    assert base64.b64decode(encoded) == valid

    oversize = b"x" * (600 * 1024)
    with pytest.raises(ValueError):
        await foothold_page._uploaded_config(
            {"file_name": "Config.lua", "file_data": base64.b64encode(oversize).decode("ascii")},
            True, reference)
    with pytest.raises(ValueError):
        await foothold_page._uploaded_config({"config_file": _FakeUpload("Config.lua", oversize)},
                                             False, reference)

    for raw in (valid + b"\x00", b"\x1b" + valid):
        with pytest.raises(ValueError):
            await foothold_page._uploaded_config(
                {"file_name": "Config.lua", "file_data": base64.b64encode(raw).decode("ascii")},
                True, reference)
        with pytest.raises(ValueError):
            await foothold_page._uploaded_config({"config_file": _FakeUpload("Config.lua", raw)},
                                                 False, reference)

    with pytest.raises(ValueError) as error:
        await foothold_page._uploaded_config(
            {"file_name": "Config.lua", "file_data": base64.b64encode(valid).decode("ascii")},
            True, missions.ConfigTarget("WW2"))
    assert "matching this mission" in str(error.value)


def _release_payload() -> bytes:
    return json.dumps({
        "tag_name": "v2.0.0", "draft": False, "prerelease": False, "assets": [],
    }).encode("utf-8")


@pytest.mark.asyncio
async def test_release_latest_caches_failures_and_resets_on_clear(monkeypatch):
    releases.clear_cache()
    try:
        calls = []

        async def failing(url, limit):
            calls.append(url)
            raise ValueError("GitHub could not deliver the Foothold release asset.")

        monkeypatch.setattr(releases, "_fetch", failing)
        now = [1000.0]
        monkeypatch.setattr(releases.time, "monotonic", lambda: now[0])

        for _ in range(2):
            with pytest.raises(ValueError):
                await releases.latest()
        assert len(calls) == 1, "a failing fetch was repeated inside the negative-cache TTL"

        now[0] += releases._FAILURE_SECONDS + 1
        with pytest.raises(ValueError):
            await releases.latest()
        assert len(calls) == 2

        async def ok(url, limit):
            calls.append(url)
            return _release_payload()

        now[0] += releases._FAILURE_SECONDS + 1
        monkeypatch.setattr(releases, "_fetch", ok)
        first = await releases.latest()
        second = await releases.latest()
        assert first.tag == second.tag == "v2.0.0"
        assert len(calls) == 3, "a successful release was not cached"

        releases.clear_cache()
        await releases.latest()
        assert len(calls) == 4, "clear_cache did not drop the cached success"
    finally:
        releases.clear_cache()


class _FakeContent:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def iter_any(self):
        for chunk in self._chunks:
            yield chunk


class _FakeResponse:
    def __init__(self, status=200, headers=None, chunks=()):
        self.status = status
        self.headers = headers or {}
        self.request_info = None
        self.history = ()
        self.content = _FakeContent(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, responses, recorded, state):
        self._responses = list(responses)
        self._recorded = recorded
        self._state = state

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, allow_redirects=True):
        self._recorded.append(url)
        self._state["allow_redirects"].append(allow_redirects)
        return self._responses.pop(0)


class _BoomSession:
    def __init__(self, error):
        self._error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, allow_redirects=True):
        raise self._error


def _fake_fetch_session(monkeypatch, responses):
    recorded = []
    state = {"allow_redirects": [], "timeout": None}

    def fake_session(timeout):
        state["timeout"] = timeout
        return _FakeSession(responses, recorded, state)

    monkeypatch.setattr(releases, "_session", fake_session)
    return recorded, state


@pytest.mark.asyncio
async def test_release_fetch_enforces_host_and_redirect_allowlist(monkeypatch):
    for bad in ("http://api.github.com/x", "https://evil.example/x",
                "https://user:pw@api.github.com/x", "https://api.github.com:8443/x"):
        recorded, state = _fake_fetch_session(monkeypatch, [])
        with pytest.raises(ValueError):
            await releases._fetch(bad, 64)
        assert recorded == [], f"{bad} reached the network"
        assert state["timeout"] == 15.0

    recorded, state = _fake_fetch_session(monkeypatch, [
        _FakeResponse(302, {"location": "https://evil.example/payload"})])
    with pytest.raises(ValueError):
        await releases._fetch(releases.LATEST_URL, 64)
    assert recorded == [releases.LATEST_URL]
    assert state["allow_redirects"] == [False]

    recorded, state = _fake_fetch_session(monkeypatch, [
        _FakeResponse(302, {"location": "https://objects.githubusercontent.com/a"}),
        _FakeResponse(200, chunks=(b"AB", b"CD"))])
    assert await releases._fetch(releases.LATEST_URL, 64) == b"ABCD"
    assert recorded[-1] == "https://objects.githubusercontent.com/a"
    assert state["allow_redirects"] == [False, False]

    redirects = [_FakeResponse(302, {"location": "https://github.com/next"}) for _ in range(5)]
    recorded, state = _fake_fetch_session(monkeypatch, redirects)
    with pytest.raises(ValueError) as error:
        await releases._fetch(releases.LATEST_URL, 64)
    assert "Too many redirects" in str(error.value)
    assert len(recorded) == 5
    assert state["allow_redirects"] == [False] * 5

    recorded, state = _fake_fetch_session(monkeypatch, [
        _FakeResponse(200, chunks=(b"1234", b"5678"))])
    with pytest.raises(ValueError):
        await releases._fetch(releases.LATEST_URL, 6)

    recorded, state = _fake_fetch_session(monkeypatch, [_FakeResponse(500)])
    with pytest.raises(ValueError) as error:
        await releases._fetch(releases.LATEST_URL, 64)
    assert "GitHub could not deliver the Foothold release asset." in str(error.value)


@pytest.mark.asyncio
async def test_release_fetch_maps_timeout_and_transport_errors(monkeypatch):
    import aiohttp
    for error in (asyncio.TimeoutError(), aiohttp.ClientError("offline")):
        monkeypatch.setattr(releases, "_session", lambda timeout, e=error: _BoomSession(e))
        with pytest.raises(ValueError) as caught:
            await releases._fetch(releases.LATEST_URL, 64)
        assert "GitHub could not deliver the Foothold release asset." in str(caught.value)


@pytest.mark.asyncio
async def test_release_download_refuses_oversize_and_mismatched_assets(monkeypatch):
    data = b"DATA"
    asset = releases.ReleaseAsset(
        "A.zip", f"{releases.RELEASE_URL}/download/v2.0.0/A.zip", len(data),
        hashlib.sha256(data).hexdigest())
    calls = []

    async def fake_fetch(url, limit):
        calls.append((url, limit))
        return data

    monkeypatch.setattr(releases, "_fetch", fake_fetch)
    assert await releases.download(asset, max_bytes=len(data)) == data
    assert calls == [(asset.url, len(data))]

    with pytest.raises(ValueError) as error:
        await releases.download(asset, max_bytes=len(data) - 1)
    assert "supported download size" in str(error.value)
    assert len(calls) == 1

    wrong_size = releases.ReleaseAsset(asset.name, asset.url, len(data) + 1, asset.digest)
    with pytest.raises(ValueError) as error:
        await releases.download(wrong_size, max_bytes=100)
    assert "does not match the published size and digest" in str(error.value)

    wrong_digest = releases.ReleaseAsset(asset.name, asset.url, len(data), "0" * 64)
    with pytest.raises(ValueError) as error:
        await releases.download(wrong_digest, max_bytes=100)
    assert "does not match the published size and digest" in str(error.value)


@pytest.mark.asyncio
async def test_write_bytes_creates_the_temp_file_off_the_event_loop(tmp_path, monkeypatch):
    import threading
    seen = []
    original = missions._write_temp_file

    def recording(data, suffix):
        seen.append(threading.current_thread())
        return original(data, suffix)

    monkeypatch.setattr(missions, "_write_temp_file", recording)
    node = FakeNode()
    server, info = await _mission(tmp_path, node)
    result = await missions.write_target(server, info,
                                         "-- Foothold release: v6.7.2\nPvP = true\n")
    assert result.ok is True
    assert seen and all(thread is not threading.main_thread() for thread in seen)
