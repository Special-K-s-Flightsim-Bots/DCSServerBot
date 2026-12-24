import pytest

from plugins.foothold import configdoc as cd

_RAW_FIXTURE = '''\
-- Foothold release: v9.9.9
-- Foothold mission version: v8.8.8
-- Foothold map: Syria Extended

local internalOnly = {
    NotASetting = true,
}

-- ============================================================================
-- Mission options
-- ============================================================================

-- A boolean setting with a help line.
-- @gui label="PvP" visibleWhen="StartNormal:true" disabledWhen="PvP:true" disabledValue="false"
PvP = false

-- A string setting; the unknown attribute is preserved.
-- @gui label="Connection Display" validValues="Arrows=arrow | Lines=line | None=none" futureAttr="keep-me" category="Mission options"
ConnectionMapStyle = "line" -- inline note

-- A numeric setting with range metadata.
-- @gui label="Night interval" min="1" max="60" step="5" validValues="Disabled=0 | 15 seconds=15 | 30 seconds=30"
NightInterval = 15

-- An expression is exposed as a raw fallback.
-- @gui label="Derived" requiredValues="A|B" requiredSet="SetOne" requiredSets="SetOne|SetTwo" linkedSetting="NightInterval" linkedKeys="Prices:item1;Ranks:item1" installPolicy="mergeRows" untickRowsWhen="NoHeavy:true:Item One|Item Two" choiceDefaultWhen="Era:Modern"
DerivedSetting = BaseValue or {}

-- @gui label="Welcome" confirmSetRowsByEra="Select rows by Era?" rowLabel="comment" requiredValues="C|D" requiredSet="SetThree" requiredSets="SetThree|SetFour"
UnknownKey = "kept"

-- An unrecognised table stays intact.
UnknownTable = {
    alpha = "A",
}

-- ============================================================================
-- Tables
-- ============================================================================

-- Checkbox rows use the row comment as label.
-- @gui label="Checkbox items" editor="checkboxTable" rowLabel="comment"
CheckboxItems = {
    -- @gui visibleWhen="PvP:true"
    ["item1"] = true, -- eras=Modern; Item One
    -- @gui requiredValues="MiG-29S"
    ["item2"] = false, -- eras=Coldwar; Item Two
}

-- @gui label="Tanker radios" editor="fieldTable" fields="frequencyMHz:Frequency MHz:number|tacanChannel:TACAN (Y):number" installPolicy="mergeRows"
TankerRadioSettings = {
    ["Blue Arco"] = { frequencyMHz = 260, tacanChannel = 101 },
    ["Red Arco"] = { frequencyMHz = 260, tacanChannel = 104 },
}

-- @gui label="Side multiplier" editor="sideMultiplier" tupleChoices="1:BlueCapPlaneEnabled:listA,listB|2:RedCapPlaneEnabled:listC"
SideMultiplier = {
    [1] = 1.0,
    [2] = 1.0,
}

-- @gui label="Startup Funds" rowLabel="comment" installPolicy="mergeRows"
StartupFunds = {
    [1] = 1000, -- Red
    [2] = 1000, -- Blue
}

-- @gui label="Allowed planes" installPolicy="mergeRows"
AllowedPlanes = {
    "F-16C_50",
    "FA-18C_hornet",
    -- "MiG-29S",
}

-- @gui label="Broken row table"
BrokenRows = {
    good = 1,
    bad = computeValue() + 2,
}
'''

FIXTURE = _RAW_FIXTURE.replace("\n", "\r\n")
FIXTURE_LF = _RAW_FIXTURE


def doc_crlf():
    return cd.parse(FIXTURE)


def test_stamps_are_parsed():
    doc = doc_crlf()
    assert {name: stamp.value for name, stamp in doc.stamps.items()} == {
        "release": "v9.9.9",
        "mission_version": "v8.8.8",
        "map": "Syria Extended",
    }
    assert doc.stamps["release"].line == 0
    assert doc.stamps["mission_version"].line == 1
    assert doc.stamps["map"].line == 2


def test_sections_in_file_order_and_keys():
    doc = doc_crlf()
    assert [section.name for section in doc.sections] == ["Mission options", "Tables"]
    assert doc.sections[0].keys == [
        "PvP", "ConnectionMapStyle", "NightInterval", "DerivedSetting", "UnknownKey",
        "UnknownTable",
    ]
    assert doc.sections[1].keys == [
        "CheckboxItems", "TankerRadioSettings", "SideMultiplier", "StartupFunds",
        "AllowedPlanes", "BrokenRows",
    ]
    assert doc.setting("PvP").section == "Mission options"
    assert doc.setting("CheckboxItems").section == "Tables"


def test_internal_function_local_assignment_is_not_a_setting():
    doc = doc_crlf()
    assert "NotASetting" not in doc
    assert "internalOnly" not in doc
    assert len(doc.settings) == 12


def test_boolean_setting_and_comments():
    setting = doc_crlf().setting("PvP")
    assert setting.value is False
    assert setting.value_type == "boolean"
    assert setting.raw_value == "false"
    assert setting.inline_comment is None
    assert setting.gui.label == "PvP"
    assert setting.gui.disabled_value == "false"
    assert [c.key for c in setting.gui.visible_when] == ["StartNormal"]
    assert setting.gui.visible_when[0].values == ("true",)
    assert [c.key for c in setting.gui.disabled_when] == ["PvP"]
    assert setting.gui.disabled_when[0].values == ("true",)
    # The comment block and @gui line directly above the key are attached.
    assert setting.comments == [
        '-- A boolean setting with a help line.',
        '-- @gui label="PvP" visibleWhen="StartNormal:true" disabledWhen="PvP:true" disabledValue="false"',
    ]


def test_string_setting_valid_values_and_unknown_attribute():
    setting = doc_crlf().setting("ConnectionMapStyle")
    assert setting.value == "line"
    assert setting.value_type == "string"
    assert setting.inline_comment == "inline note"
    assert [(c.display, c.literal) for c in setting.gui.valid_values] == [
        ("Arrows", "arrow"),
        ("Lines", "line"),
        ("None", "none"),
    ]
    # Unknown attributes never raise and are reported raw.
    assert setting.gui.unknown == {
        "futureAttr": "keep-me",
        "category": "Mission options",
    }


def test_number_setting_and_range_metadata():
    setting = doc_crlf().setting("NightInterval")
    assert setting.value == 15 and isinstance(setting.value, int)
    assert setting.value_type == "number"
    assert setting.gui.min == 1.0
    assert setting.gui.max == 60.0
    assert setting.gui.step == 5.0
    assert [c.literal for c in setting.gui.valid_values] == ["0", "15", "30"]


def test_raw_fallback_exposes_value_and_keeps_other_attributes():
    setting = doc_crlf().setting("DerivedSetting")
    assert setting.raw_fallback is True
    assert setting.value_type == "raw"
    assert setting.value is None
    assert setting.raw_value == "BaseValue or {}"
    assert setting.gui.required_values == ["A", "B"]
    assert setting.gui.required_set == "SetOne"
    assert setting.gui.required_sets == ["SetOne", "SetTwo"]
    assert setting.gui.linked_setting == "NightInterval"
    assert [(lk.setting, lk.row_key) for lk in setting.gui.linked_keys] == [
        ("Prices", "item1"),
        ("Ranks", "item1"),
    ]
    assert setting.gui.install_policy == "mergeRows"
    rules = setting.gui.untick_rows_when
    assert len(rules) == 1
    assert (rules[0].key, rules[0].literal, rules[0].rows) == (
        "NoHeavy", "true", ("Item One", "Item Two"))
    assert setting.gui.choice_default_when is not None
    assert setting.gui.choice_default_when.key == "Era"
    assert setting.gui.choice_default_when.values == ("Modern",)


def test_unknown_top_level_key_is_kept():
    setting = doc_crlf().setting("UnknownKey")
    assert setting.value == "kept"
    assert setting.value_type == "string"
    assert setting.gui.confirm_set_rows_by_era == "Select rows by Era?"
    assert setting.gui.row_label == "comment"
    assert setting.gui.required_values == ["C", "D"]
    assert setting.gui.required_set == "SetThree"
    assert setting.gui.required_sets == ["SetThree", "SetFour"]


def test_unknown_table_is_kept_as_keyed_table():
    setting = doc_crlf().setting("UnknownTable")
    assert setting.value == {"alpha": "A"}
    assert setting.table.kind == "keyed"
    assert [row.key for row in setting.table.rows] == ["alpha"]


def test_checkbox_table_rows_use_comment_as_label():
    setting = doc_crlf().setting("CheckboxItems")
    assert setting.gui.editor == "checkboxTable"
    assert setting.gui.row_label == "comment"
    assert setting.table.kind == "keyed"
    first, second = setting.table.rows
    assert (first.key, first.value, first.key_kind) == ("item1", True, "bracket_string")
    assert first.comment == "eras=Modern; Item One"
    assert first.label == "Item One"
    assert [c.key for c in first.gui.visible_when] == ["PvP"]
    assert (second.key, second.value) == ("item2", False)
    assert second.comment == "eras=Coldwar; Item Two"
    assert second.label == "Item Two"
    assert second.gui.required_values == ["MiG-29S"]
    assert setting.value == {"item1": True, "item2": False}


def test_field_table_typed_columns():
    setting = doc_crlf().setting("TankerRadioSettings")
    assert setting.gui.editor == "fieldTable"
    specs = setting.gui.fields
    assert [(s.name, s.label, s.type) for s in specs] == [
        ("frequencyMHz", "Frequency MHz", "number"),
        ("tacanChannel", "TACAN (Y)", "number"),
    ]
    assert setting.table.kind == "keyed"
    row = setting.table.rows[0]
    assert row.key == "Blue Arco"
    assert row.value == {"frequencyMHz": 260, "tacanChannel": 101}
    assert row.value_type == "table"
    assert set(row.cells) == {"frequencyMHz", "tacanChannel"}
    cell = row.cells["frequencyMHz"]
    assert (cell.label, cell.type, cell.value) == ("Frequency MHz", "number", 260)
    assert cell.value_raw == "260"


def test_plain_array_and_number_keyed_tuple_tables():
    doc = doc_crlf()
    planes = doc.setting("AllowedPlanes")
    assert planes.table.kind == "array"
    assert [row.key for row in planes.table.rows] == [1, 2]
    assert [row.value for row in planes.table.rows] == ["F-16C_50", "FA-18C_hornet"]
    assert planes.value == ["F-16C_50", "FA-18C_hornet"]

    funds = doc.setting("StartupFunds")
    assert funds.table.kind == "tuple"
    assert [(row.key, row.value, row.label) for row in funds.table.rows] == [
        (1, 1000, "Red"),
        (2, 1000, "Blue"),
    ]
    assert funds.value == {1: 1000, 2: 1000}


def test_side_multiplier_tuple_choices():
    setting = doc_crlf().setting("SideMultiplier")
    assert setting.gui.editor == "sideMultiplier"
    assert setting.table.kind == "tuple"
    assert setting.value == {1: 1.0, 2: 1.0}
    choices = setting.gui.tuple_choices
    assert [(c.index, c.setting, c.sources) for c in choices] == [
        (1, "BlueCapPlaneEnabled", ("listA", "listB")),
        (2, "RedCapPlaneEnabled", ("listC",)),
    ]


def test_row_level_raw_fallback():
    setting = doc_crlf().setting("BrokenRows")
    rows = setting.table.rows
    assert rows[0].key == "good" and rows[0].value == 1
    bad = rows[1]
    assert bad.raw_fallback is True
    assert bad.value_type == "raw"
    assert bad.value_raw == "computeValue() + 2"


def test_set_scalar_is_byte_preserving_and_keeps_crlf():
    doc = doc_crlf()
    patched = doc.set_scalar("PvP", True)
    assert patched == FIXTURE.replace("PvP = false\r\n", "PvP = true\r\n", 1)
    assert patched.count("\r\n") == FIXTURE.count("\r\n")
    assert cd.parse(patched).setting("PvP").value is True


def test_pick_valid_values_renders_saved_literal_by_current_type():
    doc = doc_crlf()

    string_pick = doc.pick_valid_value("ConnectionMapStyle", "none")
    assert string_pick == FIXTURE.replace(
        'ConnectionMapStyle = "line"', 'ConnectionMapStyle = "none"', 1)
    assert "\r\n" in string_pick

    number_pick = doc.pick_valid_value("NightInterval", "30")
    assert number_pick == FIXTURE.replace(
        "NightInterval = 15", "NightInterval = 30", 1)

    with pytest.raises(ValueError):
        doc.pick_valid_value("NightInterval", "99")


def test_toggle_table_row_only_changes_the_boolean_literal():
    doc = doc_crlf()
    patched = doc.toggle_table_row("CheckboxItems", "item2")
    assert patched == FIXTURE.replace(
        '    ["item2"] = false, -- eras=Coldwar; Item Two\r\n',
        '    ["item2"] = true, -- eras=Coldwar; Item Two\r\n', 1)
    assert cd.parse(patched).setting("CheckboxItems").table.rows[1].value is True
    with pytest.raises(cd.UnsupportedEditError):
        doc.toggle_table_row("AllowedPlanes", 1)


def test_edit_field_table_cell_only_changes_the_value():
    doc = doc_crlf()
    patched = doc.edit_field_table_cell("TankerRadioSettings", "Blue Arco", "frequencyMHz", 261.5)
    assert patched == FIXTURE.replace(
        '["Blue Arco"] = { frequencyMHz = 260, tacanChannel = 101 }',
        '["Blue Arco"] = { frequencyMHz = 261.5, tacanChannel = 101 }', 1)
    assert patched.count("\r\n") == FIXTURE.count("\r\n")


def test_add_row_checkbox_table_inserts_one_line():
    doc = doc_crlf()
    patched = doc.add_row("CheckboxItems", "item3", True, comment="eras=Vietnam; Item Three")
    added = '    ["item3"] = true, -- eras=Vietnam; Item Three\r\n'
    assert patched.count(added) == 1
    probed = patched.replace(added, "", 1)
    assert probed == FIXTURE
    assert patched.count("\r\n") == FIXTURE.count("\r\n") + 1
    doc2 = cd.parse(patched)
    assert doc2.setting("CheckboxItems").table.rows[-1].label == "Item Three"


def test_add_row_field_table_renders_typed_cells_and_uses_lf_for_lf_file():
    doc = cd.parse(FIXTURE_LF)
    patched = doc.add_row("TankerRadioSettings", "Green Arco",
                          {"frequencyMHz": 270, "tacanChannel": 105})
    added = '    ["Green Arco"] = { frequencyMHz = 270, tacanChannel = 105 },\n'
    assert patched.count(added) == 1
    assert patched.replace(added, "", 1) == FIXTURE_LF
    assert "\r\n" not in patched
    assert cd.parse(patched).setting("TankerRadioSettings").table.rows[-1].value == {
        "frequencyMHz": 270, "tacanChannel": 105}


def test_add_row_array_and_tuple_tables():
    doc = doc_crlf()
    patched = doc.add_row("AllowedPlanes", None, "A-10C")
    added = '    "A-10C",\r\n'
    assert patched.replace(added, "", 1) == FIXTURE

    patched_tuple = doc.add_row("StartupFunds", 3, 500, comment="Green")
    added_tuple = '    [3] = 500, -- Green\r\n'
    assert patched_tuple.replace(added_tuple, "", 1) == FIXTURE
    assert cd.parse(patched_tuple).setting("StartupFunds").table.rows[-1].key == 3


def test_add_row_adds_missing_separator_to_previous_row_only_when_needed():
    text = "Test = {\r\n    [1] = 10\r\n}\r\n"
    doc = cd.parse(text)
    patched = doc.add_row("Test", 2, 20)
    assert patched == "Test = {\r\n    [1] = 10,\r\n    [2] = 20,\r\n}\r\n"


def test_add_row_refuses_a_duplicate_row_key():
    doc = doc_crlf()
    with pytest.raises(cd.UnsupportedEditError) as excinfo:
        doc.add_row("CheckboxItems", "item1", False)
    assert "already has a row keyed 'item1'" in str(excinfo.value)
    assert doc.text == FIXTURE


def test_remove_row_removes_row_and_its_attached_comments():
    doc = doc_crlf()
    patched = doc.remove_row("CheckboxItems", "item1")
    removed = (
        '    -- @gui visibleWhen="PvP:true"\r\n'
        '    ["item1"] = true, -- eras=Modern; Item One\r\n'
    )
    assert removed in FIXTURE
    assert patched == FIXTURE.replace(removed, "", 1)
    assert patched.count("\r\n") == FIXTURE.count("\r\n") - 2
    doc2 = cd.parse(patched)
    assert [row.key for row in doc2.setting("CheckboxItems").table.rows] == ["item2"]


def test_remove_row_array_item():
    doc = doc_crlf()
    patched = doc.remove_row("AllowedPlanes", 2)
    assert patched == FIXTURE.replace('    "FA-18C_hornet",\r\n', "", 1)
    assert [row.key for row in cd.parse(patched).setting("AllowedPlanes").table.rows] == [1]


def test_table_and_raw_edits_are_refused_where_unsupported():
    doc = doc_crlf()
    with pytest.raises(cd.UnsupportedEditError):
        doc.set_scalar("CheckboxItems", True)
    with pytest.raises(cd.UnsupportedEditError):
        doc.set_scalar("DerivedSetting", 1)
    with pytest.raises(KeyError):
        doc.remove_row("UnknownTable", "missing")


def test_syntax_check_compiles_lua51_without_executing():
    ok = cd.check_syntax(FIXTURE)
    assert ok.ok is True
    assert ok.mechanism == "lupa.lua51"
    assert ok.error is None

    broken = cd.check_syntax("FootholdConfig = {\n")
    assert broken.ok is False
    assert broken.error
    assert broken.mechanism == "lupa.lua51"

    # A top-level error() call must compile (syntax check only, never executed).
    not_run = cd.check_syntax('error("must not run")')
    assert not_run.ok is True


def test_edits_raise_lua_syntax_error_when_validation_fails(monkeypatch):
    doc = doc_crlf()
    monkeypatch.setattr(cd, "check_syntax", lambda text: cd.SyntaxResult(
        False, "synthetic syntax failure", "lupa.lua51"))
    with pytest.raises(cd.LuaSyntaxError, match="synthetic syntax failure"):
        doc.set_scalar("PvP", True)
    # validate=False returns the patched text without asking the compiler.
    assert doc.set_scalar("PvP", True, validate=False).endswith("}\r\n")


_RAW_EXT_FIXTURE = '''\
-- Foothold release: v1.2.3

-- A dotted table key with a side multiplier editor.
-- @gui label="AI Spawn Speed Scaling" editor="sideMultiplier"
GlobalSettings.difficultyScaling = { [1]=1.0, [2]=1.0 }

GlobalSettings = GlobalSettings or {}

AIEN.config = AIEN.config or {}
AIEN.config.blueAI = true -- blue reactions
AIEN.config.redAI = false

-- @gui disabledWhen="RadioMenuStopSupplies|PvP:true"
NoAIBlueSupplies = false

-- @gui visibleWhen="PvP|PvEKillableAwacs:true"
ReplaceAwacs = true

Era = "Modern"

FootholdLocale = "EN"

-- @gui validValues="Easy=easy | Medium=medium"
CapDifficulty = "medium"

-- @gui validValues="Arrows=arrow | Lines=line"
ConnectionMapStyle = "line"

MessageOfTheDay = {
    enabled = false, -- Set to true to show this message.
    durationSec = 15,
    intervalSec = 1800,
    text =
[[Welcome to our server.]],
}

-- @gui installPolicy="replaceTable" rowLabel="comment"
ShopPrices = {
\tsmoke         = 20,   -- Smoke markers
    flare         = 20,   -- Flare markers
    note          = "hi", -- A string row
}

-- @gui label="AWACS frequencies" installPolicy="mergeRows"
AWACSRadioFrequencies = {
    ["Blue AWACS 1"] = 251,
    -- @gui visibleWhen="PvP:true"
    ["Red AWACS 1"] = 252,
}

-- @gui label="CTLD Items" editor="linkedTable" fields="self.available:Available:boolean:true|self.price:Price:number:0|self.reqRank:Rank:number:0" installPolicy="mergeRows" rowLabel="comment"
CTLDPrices = {
    ["Engineer soldier"] = { available = true, price = 50, reqRank = 1 }, -- Blue Engineer soldier
}

-- @gui label="Restricted Weapons" editor="bucket" activeLabel="Restricted"
RestrictedWeapons = {
    "a", -- first
    -- "b", -- second
    "c",
}
'''

FIXTURE_EXT = _RAW_EXT_FIXTURE.replace("\n", "\r\n")


def doc_ext():
    return cd.parse(FIXTURE_EXT)


def test_dotted_keys_parse_with_full_key_and_spans():
    doc = doc_ext()
    scaling = doc.setting("GlobalSettings.difficultyScaling")
    assert scaling.value_type == "table"
    assert scaling.value == {1: 1.0, 2: 1.0}
    assert scaling.table.kind == "tuple"
    assert scaling.gui.editor == "sideMultiplier"
    assert scaling.raw_value == "{ [1]=1.0, [2]=1.0 }"

    blue = doc.setting("AIEN.config.blueAI")
    assert blue.value is True
    assert blue.value_type == "boolean"
    assert blue.inline_comment == "blue reactions"
    assert doc.setting("AIEN.config.redAI").value is False

    # The `NAME = NAME or {}` guards stay raw and are not confused with dotted keys.
    assert doc.setting("GlobalSettings").raw_fallback is True
    assert doc.setting("GlobalSettings").raw_value == "GlobalSettings or {}"
    assert doc.setting("AIEN.config").raw_fallback is True
    assert doc.setting("AIEN.config").raw_value == "AIEN.config or {}"

    assert "GlobalSettings.difficultyScaling" in doc
    assert "AIEN.config.blueAI" in doc
    assert "blueAI" not in doc


def test_dotted_key_edits_keep_bytes_and_crlf():
    doc = doc_ext()
    patched = doc.set_scalar("AIEN.config.blueAI", False)
    assert patched == FIXTURE_EXT.replace(
        "AIEN.config.blueAI = true -- blue reactions",
        "AIEN.config.blueAI = false -- blue reactions", 1)
    assert patched.count("\r\n") == FIXTURE_EXT.count("\r\n")

    scaling = doc.set_table_row_value("GlobalSettings.difficultyScaling", 1, 1.5)
    assert scaling == FIXTURE_EXT.replace(
        "{ [1]=1.0, [2]=1.0 }", "{ [1]=1.5, [2]=1.0 }", 1)


def test_condition_key_alternatives_are_parsed():
    doc = doc_ext()
    visible = doc.setting("ReplaceAwacs").gui.visible_when
    assert len(visible) == 1
    assert visible[0].alternatives == ("PvP", "PvEKillableAwacs")
    assert visible[0].key == "PvP"
    assert visible[0].values == ("true",)

    disabled = doc.setting("NoAIBlueSupplies").gui.disabled_when
    assert disabled[0].alternatives == ("RadioMenuStopSupplies", "PvP")
    assert disabled[0].key == "RadioMenuStopSupplies"
    assert disabled[0].values == ("true",)

    row_conditions = doc.setting("AWACSRadioFrequencies").table.rows[1].gui.visible_when
    assert row_conditions[0].alternatives == ("PvP",)
    assert row_conditions[0].values == ("true",)


def test_effective_choices_metadata_takes_precedence():
    doc = doc_ext()
    era = doc.setting("Era")
    assert [(c.display, c.literal) for c in era.effective_choices] == [
        ("Modern", '"Modern"'),
        ("Coldwar", '"Coldwar"'),
        ("Gulfwar", '"Gulfwar"'),
        ("Vietnam", '"Vietnam"'),
    ]
    locale = doc.setting("FootholdLocale")
    assert [(c.display, c.literal) for c in locale.effective_choices] == [
        ("EN", '"EN"'), ("DE", '"DE"'), ("FR", '"FR"'), ("ES", '"ES"'), ("RU", '"RU"'),
        ("PT-BR", '"PT-BR"'), ("TR", '"TR"'), ("IT", '"IT"'),
        ("zh-CN", '"zh-CN"'), ("zh-TW", '"zh-TW"'),
    ]
    # Metadata choices replace the file's `@gui validValues` list.
    cap = doc.setting("CapDifficulty")
    assert [(c.display, c.literal) for c in cap.effective_choices] == [
        ("easy", '"easy"'),
        ("medium", '"medium"'),
        ("hard", '"hard"'),
    ]
    # A setting without metadata keeps the file's own validValues.
    style = doc.setting("ConnectionMapStyle")
    assert [(c.display, c.literal) for c in style.effective_choices] == [
        ("Arrows", "arrow"), ("Lines", "line"),
    ]


def test_pick_valid_value_uses_effective_choices():
    doc = doc_ext()
    patched = doc.pick_valid_value("CapDifficulty", '"hard"')
    assert patched == FIXTURE_EXT.replace(
        'CapDifficulty = "medium"', 'CapDifficulty = "hard"', 1)
    with pytest.raises(ValueError):
        doc.pick_valid_value("CapDifficulty", '"expert"')
    # The unquoted metadata literal is not the stored literal form.
    with pytest.raises(ValueError):
        doc.pick_valid_value("CapDifficulty", "hard")

    era = doc.pick_valid_value("Era", '"Vietnam"')
    assert era == FIXTURE_EXT.replace('Era = "Modern"', 'Era = "Vietnam"', 1)

    # File validValues still work without metadata.
    style = doc.pick_valid_value("ConnectionMapStyle", "line")
    assert style == FIXTURE_EXT


def test_metadataless_setting_effective_choices_is_empty_without_valid_values():
    doc = doc_ext()
    assert doc.setting("NoAIBlueSupplies").effective_choices == []


def test_flatten_as_entries_and_child_accessor():
    doc = doc_ext()
    motd = doc.setting("MessageOfTheDay")
    assert motd.flatten_as_entries is True
    assert [child.key for child in motd.children] == [
        "MessageOfTheDay.enabled",
        "MessageOfTheDay.durationSec",
        "MessageOfTheDay.intervalSec",
        "MessageOfTheDay.text",
    ]
    enabled = motd.child("enabled")
    assert (enabled.value, enabled.value_type, enabled.raw_value) == (False, "boolean", "false")
    assert motd.child("durationSec").value == 15
    text = motd.child("text")
    assert text.value_type == "string"
    assert text.raw_value.startswith("[[")
    assert text.value == "Welcome to our server."
    with pytest.raises(KeyError):
        motd.child("missing")

    assert doc.setting("ShopPrices").flatten_as_entries is False
    assert doc.setting("AWACSRadioFrequencies").flatten_as_entries is False
    # A `layout="fields"` table whose children are all strings flattens too.
    fields_doc = cd.parse(
        '-- @gui label="Words" layout="fields"\nWords = {\r\n    one = "",\r\n}\r\n')
    assert fields_doc.setting("Words").flatten_as_entries is True


def test_set_table_row_value_only_changes_the_literal():
    doc = doc_ext()
    patched = doc.set_table_row_value("ShopPrices", "smoke", 25)
    assert patched == FIXTURE_EXT.replace(
        "\tsmoke         = 20,   -- Smoke markers",
        "\tsmoke         = 25,   -- Smoke markers", 1)
    assert patched.count("\r\n") == FIXTURE_EXT.count("\r\n")
    assert cd.parse(patched).setting("ShopPrices").table.row("smoke").value == 25

    quoted = doc.set_table_row_value("ShopPrices", "note", "bye")
    assert quoted == FIXTURE_EXT.replace(
        'note          = "hi", -- A string row',
        'note          = "bye", -- A string row', 1)
    assert cd.parse(quoted).setting("ShopPrices").table.row("note").value == "bye"

    with pytest.raises(ValueError):
        doc.set_table_row_value("ShopPrices", "smoke", "not-a-number")
    with pytest.raises(ValueError):
        doc.set_table_row_value("ShopPrices", "smoke", True)
    with pytest.raises(cd.UnsupportedEditError):
        doc.set_table_row_value("CTLDPrices", "Engineer soldier", 1)
    with pytest.raises(KeyError):
        doc.set_table_row_value("ShopPrices", "missing", 1)


def test_linked_table_tuple_fields_map_to_bare_cell_names():
    doc = doc_ext()
    setting = doc.setting("CTLDPrices")
    assert setting.gui.editor == "linkedTable"
    assert [(s.name, s.label, s.type) for s in setting.gui.fields] == [
        ("available", "Available", "boolean"),
        ("price", "Price", "number"),
        ("reqRank", "Rank", "number"),
    ]
    row = setting.table.row("Engineer soldier")
    assert set(row.cells) == {"available", "price", "reqRank"}
    assert row.cells["available"].label == "Available"
    assert row.cells["available"].type == "boolean"
    assert row.cells["price"].value == 50

    patched = doc.edit_field_table_cell("CTLDPrices", "Engineer soldier", "available", False)
    assert patched == FIXTURE_EXT.replace(
        '{ available = true, price = 50, reqRank = 1 }, -- Blue Engineer soldier',
        '{ available = false, price = 50, reqRank = 1 }, -- Blue Engineer soldier', 1)
    priced = doc.edit_field_table_cell("CTLDPrices", "Engineer soldier", "price", 60)
    assert priced == FIXTURE_EXT.replace(
        '{ available = true, price = 50, reqRank = 1 }, -- Blue Engineer soldier',
        '{ available = true, price = 60, reqRank = 1 }, -- Blue Engineer soldier', 1)


def test_string_list_splits_active_and_commented_items():
    doc = doc_ext()
    lines = _RAW_EXT_FIXTURE.split("\n")
    string_list = doc.setting("RestrictedWeapons").string_list
    assert string_list is not None
    assert [(item.value, item.line, item.indent, item.comment)
            for item in string_list.active] == [
        ("a", lines.index('    "a", -- first'), "    ", "first"),
        ("c", lines.index('    "c",'), "    ", None),
    ]
    assert [(item.value, item.line, item.indent, item.comment)
            for item in string_list.commented] == [
        ("b", lines.index('    -- "b", -- second'), "    ", "second"),
    ]
    # Keyed tables are not string lists.
    assert doc.setting("ShopPrices").string_list is None


def test_string_list_deactivate_activate_round_trips_bytes():
    doc = doc_ext()
    inactive = doc.set_string_list_item_active("RestrictedWeapons", "a", False)
    assert inactive == FIXTURE_EXT.replace(
        '    "a", -- first\r\n', '    -- "a", -- first\r\n', 1)
    assert inactive.count("\r\n") == FIXTURE_EXT.count("\r\n")
    assert cd.check_syntax(inactive).ok is True

    active_again = cd.parse(inactive).set_string_list_item_active(
        "RestrictedWeapons", "a", True)
    assert active_again == FIXTURE_EXT

    # Activating a commented item keeps its indent and trailing comment.
    activated = doc.set_string_list_item_active("RestrictedWeapons", "b", True)
    assert activated == FIXTURE_EXT.replace(
        '    -- "b", -- second\r\n', '    "b", -- second\r\n', 1)
    assert cd.check_syntax(activated).ok is True
    assert cd.parse(activated).set_string_list_item_active(
        "RestrictedWeapons", "b", False) == FIXTURE_EXT


def test_string_list_item_state_is_idempotent_and_rejects_unknown():
    doc = doc_ext()
    assert doc.set_string_list_item_active("RestrictedWeapons", "a", True) == FIXTURE_EXT
    assert doc.set_string_list_item_active("RestrictedWeapons", "b", False) == FIXTURE_EXT
    with pytest.raises(cd.UnsupportedEditError):
        doc.set_string_list_item_active("RestrictedWeapons", "zzz", True)
    with pytest.raises(cd.UnsupportedEditError):
        doc.set_string_list_item_active("ShopPrices", "smoke", False)


def test_string_list_add_and_remove_items():
    doc = doc_ext()
    added = doc.add_string_list_item("RestrictedWeapons", "d")
    assert added == FIXTURE_EXT.replace(
        '    "c",\r\n}', '    "c",\r\n    "d",\r\n}', 1)
    assert cd.check_syntax(added).ok is True
    assert [item.value for item in cd.parse(added).setting(
        "RestrictedWeapons").string_list.active] == ["a", "c", "d"]

    added_commented = doc.add_string_list_item(
        "RestrictedWeapons", "e", active=False, comment="later")
    assert added_commented == FIXTURE_EXT.replace(
        '    "c",\r\n}', '    "c",\r\n    -- "e", -- later\r\n}', 1)
    assert cd.check_syntax(added_commented).ok is True
    parsed = cd.parse(added_commented)
    assert parsed.setting("RestrictedWeapons").string_list.commented[-1].value == "e"

    with pytest.raises(cd.UnsupportedEditError):
        doc.add_string_list_item("RestrictedWeapons", "a")

    removed_active = doc.remove_string_list_item("RestrictedWeapons", "c")
    assert removed_active == FIXTURE_EXT.replace('    "c",\r\n', "", 1)
    assert cd.check_syntax(removed_active).ok is True

    removed_commented = doc.remove_string_list_item("RestrictedWeapons", "b")
    assert removed_commented == FIXTURE_EXT.replace('    -- "b", -- second\r\n', "", 1)

    with pytest.raises(cd.UnsupportedEditError):
        doc.remove_string_list_item("RestrictedWeapons", "zzz")


def test_string_list_add_adds_missing_separator_to_previous_item():
    text = 'Items = {\r\n    "a"\r\n}\r\n'
    doc = cd.parse(text)
    patched = doc.add_string_list_item("Items", "b")
    assert patched == 'Items = {\r\n    "a",\r\n    "b",\r\n}\r\n'
    assert cd.check_syntax(patched).ok is True


_RAW_CHOICE_FIXTURE = '''\
-- Foothold release: v1.2.3

-- Controls whether SAM groups are hidden on MFDs.
-- Valid values only: false | true | "random"
-- false    = always shown on MFD
-- true     = always hidden on MFD
-- "random" = 50% chance hidden on each spawn
HideSAMOnMFD = "random" -- if random, use "random" (string)

-- Valid: "Average", "Good", "High", "Excellent", "Random" (case-insensitive).
RedAiGroundSkill = "Excellent" -- AI skill used for spawned RED zone ground defenses.

-- Valid: "Average", "Good", "High", "Excellent", "Random" (case-insensitive).
BlueAiGroundSkill = "Excellent" -- AI skill used for spawned BLUE zone ground defenses.

-- Valid values: "easy" | "medium" | "hard"
-- @gui disabledWhen="PvP:true"
CapDifficulty = "medium"

-- @gui disabledWhen="PvP:true"
CasDifficulty = "medium"

-- @gui disabledWhen="PvP:true"
SeadDifficulty = "medium"

-- @gui disabledWhen="PvP:true"
RunwayStrikeDifficulty = "medium"

-- @gui disabledWhen="PvP:true"
FriendlyCapSupport = "medium"

-- @gui disabledWhen="PvP:true"
FriendlyCasSupport = "medium"

-- @gui disabledWhen="PvP:true"
FriendlySeadSupport = "medium"

-- Valid values: "easy" | "medium" | "hard"
RedReactiveDifficulty = "medium"

-- Maximum detection range choices shown in the player F10 EWRS menu.
-- Valid values: 10 | 20 | 40 | 60 | 80 | 100 | 150
ewrs_maxRangeKm = 150 -- Highest metric EWRS detection range option.

-- Maximum detection range choices shown in the player F10 EWRS menu.
-- Valid values: 5 | 10 | 20 | 40 | 60 | 80 | 100
ewrs_maxRangeNm = 100 -- Highest imperial EWRS detection range option.

-- Valid values: "self" | "bulls"
ewrs_defaultReference = "self" -- Default BRA reference.

-- Valid values: "imperial" | "metric"
ewrs_defaultMeasurements = "imperial" -- Default EWRS units.

-- Valid choices are "red" and "green".
-- @gui validValues="Arrows=arrow | Lines=line"
ConnectionDisplay = "line"

PvP = false
'''

FIXTURE_CHOICES = _RAW_CHOICE_FIXTURE.replace("\n", "\r\n")


def doc_choices():
    return cd.parse(FIXTURE_CHOICES)


def test_effective_choices_hidesamonmfd_mixed_literals():
    setting = doc_choices().setting("HideSAMOnMFD")
    assert setting.value == "random"
    assert [(c.display, c.literal) for c in setting.effective_choices] == [
        ("false", "false"),
        ("true", "true"),
        ("random", '"random"'),
    ]


def test_effective_choices_prose_skill_choices():
    doc = doc_choices()
    expected = [
        ("Average", '"Average"'),
        ("Good", '"Good"'),
        ("High", '"High"'),
        ("Excellent", '"Excellent"'),
        ("Random", '"Random"'),
    ]
    for key in ("RedAiGroundSkill", "BlueAiGroundSkill"):
        assert [(c.display, c.literal) for c in doc.setting(key).effective_choices] == expected


def test_effective_choices_known_difficulty_and_numeric():
    doc = doc_choices()
    for key in ("CapDifficulty", "CasDifficulty", "SeadDifficulty",
                "RunwayStrikeDifficulty", "FriendlyCapSupport", "FriendlyCasSupport",
                "FriendlySeadSupport", "RedReactiveDifficulty"):
        assert [(c.display, c.literal) for c in doc.setting(key).effective_choices] == [
            ("easy", '"easy"'), ("medium", '"medium"'), ("hard", '"hard"')], key
    assert [(c.display, c.literal) for c in doc.setting("ewrs_maxRangeKm").effective_choices] == [
        ("10", "10"), ("20", "20"), ("40", "40"), ("60", "60"),
        ("80", "80"), ("100", "100"), ("150", "150")]
    assert [(c.display, c.literal) for c in doc.setting("ewrs_maxRangeNm").effective_choices] == [
        ("5", "5"), ("10", "10"), ("20", "20"), ("40", "40"),
        ("60", "60"), ("80", "80"), ("100", "100")]
    assert [(c.display, c.literal)
            for c in doc.setting("ewrs_defaultReference").effective_choices] == [
        ("self", '"self"'), ("bulls", '"bulls"')]
    assert [(c.display, c.literal)
            for c in doc.setting("ewrs_defaultMeasurements").effective_choices] == [
        ("imperial", '"imperial"'), ("metric", '"metric"')]


def test_effective_choices_valid_values_and_metadata_still_win():
    doc = doc_choices()
    # @gui validValues beats the prose heuristic even when the prose names quoted tokens.
    assert [(c.display, c.literal)
            for c in doc.setting("ConnectionDisplay").effective_choices] == [
        ("Arrows", "arrow"), ("Lines", "line")]
    # Metadata choices stay the override over prose and validValues.
    assert [(c.display, c.literal) for c in doc.setting("CapDifficulty").effective_choices] == [
        ("easy", '"easy"'), ("medium", '"medium"'), ("hard", '"hard"')]


def test_pick_valid_value_accepts_mixed_literals():
    doc = doc_choices()
    patched = doc.pick_valid_value("HideSAMOnMFD", "false")
    assert patched == FIXTURE_CHOICES.replace(
        'HideSAMOnMFD = "random"', "HideSAMOnMFD = false", 1)
    assert cd.parse(patched).setting("HideSAMOnMFD").value is False
    back = cd.parse(patched).pick_valid_value("HideSAMOnMFD", '"random"')
    assert back == FIXTURE_CHOICES
    as_true = doc.pick_valid_value("HideSAMOnMFD", "true")
    assert as_true == FIXTURE_CHOICES.replace(
        'HideSAMOnMFD = "random"', "HideSAMOnMFD = true", 1)
    with pytest.raises(ValueError):
        doc.pick_valid_value("HideSAMOnMFD", "random")

    # A mixed setting whose current value is a bare boolean still takes both kinds.
    as_false = cd.parse(patched)
    assert [(c.display, c.literal) for c in as_false.setting("HideSAMOnMFD").effective_choices] == [
        ("false", "false"), ("true", "true"), ("random", '"random"')]
    rerandom = as_false.pick_valid_value("HideSAMOnMFD", '"random"')
    assert rerandom == FIXTURE_CHOICES

    assert doc.pick_valid_value("ewrs_maxRangeKm", "100") == FIXTURE_CHOICES.replace(
        "ewrs_maxRangeKm = 150", "ewrs_maxRangeKm = 100", 1)
    with pytest.raises(ValueError):
        doc.pick_valid_value("ewrs_maxRangeKm", "999")
